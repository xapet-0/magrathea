/* ************************************************************************** */
/*                                                                            */
/*   sandbox_harness.c                                                        */
/*   1337 / 42 Deepthought Strict C Sandbox & Memory Leak Auditor (v2.4)      */
/*   Gen-4/Gen-5 Integration:                                                 */
/*   - Uses Magrathea Arena Adapter (dt_arena / tsoding/arena mmap backend)   */
/*     for harness-owned tracking node slabs and harness scratch buffers      */
/*   - Guarantees strict domain separation between Harness Arena memory       */
/*     (mmap anonymous regions) and Student Heap (__wrap_malloc/free)         */
/*   - Detects illegal student free()/realloc() of Harness Arena pointers     */
/*   - Emits real measured Arena & Heap telemetry via DT_ARENA_STATS_FILE     */
/*   - Supports both -Wl,--wrap=malloc student linking and direct Criterion   */
/*     unit-test linking (DT_UNIT_TEST_MODE) with libgcov flush before _exit  */
/* ************************************************************************** */

#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <signal.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#ifdef __APPLE__
#include <crt_externs.h>
#endif

#ifndef DT_ARENA_EXTERNAL_LINK
#if defined(__has_include)
#if __has_include("../trusted_harness/dt_arena.c")
#include "../trusted_harness/dt_arena.c"
#elif __has_include("dt_arena.c")
#include "dt_arena.c"
#else
#error "Cannot locate trusted_harness/dt_arena.c"
#endif
#else
#include "../trusted_harness/dt_arena.c"
#endif
#else
#include "dt_arena.h"
#endif

#if defined(__has_include)
#if __has_include("../trusted_harness/dt_sandbox_harness.h")
#include "../trusted_harness/dt_sandbox_harness.h"
#elif __has_include("dt_sandbox_harness.h")
#include "dt_sandbox_harness.h"
#endif
#endif

#ifdef DT_WRAP_MALLOC

#ifdef DT_COVERAGE_INSTRUMENTED
extern void __gcov_dump(void);
static void dt_cov_flush_before_exit(void)
{
	__gcov_dump();
}
#else
static void dt_cov_flush_before_exit(void)
{
}
#endif

#define DT_LEFT_REDZONE_SIZE 16
#define DT_RIGHT_REDZONE_SIZE 16
#define DT_LEFT_CANARY 0x5A
#define DT_RIGHT_CANARY 0xA5

#define DT_HASH_BUCKETS 16384
#define DT_STATIC_POOL_NODES 64
#define DT_SLAB_NODES 512
#define DT_DEFAULT_MAX_ALLOCS 1048576

typedef struct s_alloc_node {
	void *user_ptr;
	void *raw_ptr;
	size_t size;
	int active;
	struct s_alloc_node *next;
} t_alloc_node;

static t_alloc_node *g_buckets[DT_HASH_BUCKETS];
static t_alloc_node g_static_pool[DT_STATIC_POOL_NODES];
static size_t g_static_used = 0;
static t_alloc_node *g_free_nodes = NULL;
static size_t g_total_tracked = 0;
static size_t g_inactive_nodes = 0;
static size_t g_max_allocs = DT_DEFAULT_MAX_ALLOCS;

static dt_arena_t g_harness_arena;
static int g_harness_arena_ready = 0;

static int g_malloc_calls = 0;
static int g_free_calls = 0;
static int g_fail_at = -1;
static int g_chunk_read = -1;
static int g_check_leaks = -1;
#if defined(__STDC_VERSION__) && __STDC_VERSION__ >= 201112L
#define DT_THREAD_LOCAL _Thread_local
#else
#define DT_THREAD_LOCAL __thread
#endif
static DT_THREAD_LOCAL int g_in_hook = 0;
static volatile int g_dt_lock = 0;
static int g_audit_done = 0;
static int g_exit_status = 0;
static int g_env_initialized = 0;
static size_t g_reclaim_cursor = 0;
static char g_arena_stats_file[4096];

static inline void dt_lock(void)
{
	while (__atomic_test_and_set(&g_dt_lock, __ATOMIC_ACQUIRE)) {
	}
}

static inline void dt_unlock(void)
{
	__atomic_clear(&g_dt_lock, __ATOMIC_RELEASE);
}

#if defined(DT_UNIT_TEST_MODE) || defined(DT_DARWIN_INTERPOSE)
static void *__real_malloc(size_t size)
{
	return (malloc(size));
}
static void *__real_calloc(size_t nmemb, size_t size)
{
	return (calloc(nmemb, size));
}
static void *__real_realloc(void *ptr, size_t size)
{
	return (realloc(ptr, size));
}
static char *__real_strdup(const char *s)
{
	return (strdup(s));
}
static void __real_free(void *ptr)
{
	free(ptr);
}
static ssize_t __real_read(int fd, void *buf, size_t c)
{
	return (read(fd, buf, c));
}
static void __real_exit(int status) __attribute__((noreturn));
static void __real__exit(int status) __attribute__((noreturn));
static void __real__Exit(int status) __attribute__((noreturn));
static void __real_exit(int status)
{
	dt_cov_flush_before_exit();
#ifdef DT_DARWIN_INTERPOSE
	exit(status);
#else
	_exit(status);
#endif
}
static void __real__exit(int status)
{
	dt_cov_flush_before_exit();
	_exit(status);
}
static void __real__Exit(int status)
{
	dt_cov_flush_before_exit();
	_Exit(status);
}
#else
extern void *__real_malloc(size_t size);
extern void *__real_calloc(size_t nmemb, size_t size);
extern void *__real_realloc(void *ptr, size_t size);
extern char *__real_strdup(const char *s);
extern void __real_free(void *ptr);
extern ssize_t __real_read(int fd, void *buf, size_t count);
extern void __real_exit(int status) __attribute__((noreturn));
extern void __real__exit(int status) __attribute__((noreturn));
extern void __real__Exit(int status) __attribute__((noreturn));
#endif

static void dt_terminate_with_code(int code) __attribute__((noreturn));
static void dt_terminate_with_code(int code)
{
	fflush(stderr);
	dt_cov_flush_before_exit();
#ifdef __APPLE__
	/* DYLD interposition calls original exit hooks directly; use _exit
	 * after cleanup. */
#ifdef DT_DARWIN_INTERPOSE
	(void)dt_cov_flush_before_exit;
	_exit(code);
#else
	__real__exit(code);
#endif
#else
	__real__exit(code);
#endif
}

static void dt_ensure_harness_arena_locked(void)
{
	if (!g_harness_arena_ready) {
		if (dt_arena_init(&g_harness_arena) == 0) {
			g_harness_arena_ready = 1;
			t_alloc_node *init_slab =
			    (t_alloc_node *)dt_arena_alloc_aligned(
				&g_harness_arena,
				sizeof(t_alloc_node) * DT_SLAB_NODES,
				_Alignof(t_alloc_node));
			if (init_slab) {
				for (size_t i = 0; i < DT_SLAB_NODES; i++) {
					init_slab[i].next = g_free_nodes;
					g_free_nodes = &init_slab[i];
				}
			}
		}
	}
}

/* Public Harness Arena API for synthesized test drivers (__dt_main.c /
 * __dt_oracle_*.c) */
dt_arena_t *dt_harness_arena(void)
{
	dt_lock();
	dt_ensure_harness_arena_locked();
	dt_unlock();
	return (&g_harness_arena);
}

void *dt_harness_alloc(size_t size_bytes)
{
	dt_lock();
	dt_ensure_harness_arena_locked();
	void *p = dt_arena_alloc_aligned(&g_harness_arena, size_bytes, 16);
	dt_unlock();
	return (p);
}

char *dt_harness_strdup(const char *s)
{
	dt_lock();
	dt_ensure_harness_arena_locked();
	char *p = dt_arena_strdup(&g_harness_arena, s);
	dt_unlock();
	return (p);
}

dt_arena_mark_t dt_harness_mark(void)
{
	dt_lock();
	dt_ensure_harness_arena_locked();
	dt_arena_mark_t m = dt_arena_mark(&g_harness_arena);
	dt_unlock();
	return (m);
}

int dt_harness_rewind(dt_arena_mark_t m)
{
	dt_lock();
	dt_ensure_harness_arena_locked();
	int r = dt_arena_rewind(&g_harness_arena, m);
	dt_unlock();
	return (r);
}

void dt_harness_reset_state(void)
{
	dt_lock();
	for (size_t b = 0; b < DT_HASH_BUCKETS; b++) {
		t_alloc_node *cur = g_buckets[b];
		while (cur) {
			if (cur->active && cur->raw_ptr) {
				__real_free(cur->raw_ptr);
				cur->raw_ptr = NULL;
				cur->active = 0;
			}
			cur = cur->next;
		}
		g_buckets[b] = NULL;
	}
	if (g_harness_arena_ready) {
		dt_arena_destroy(&g_harness_arena);
		g_harness_arena_ready = 0;
	}
	g_free_nodes = NULL;
	g_static_used = 0;
	g_total_tracked = 0;
	g_inactive_nodes = 0;
	g_max_allocs = DT_DEFAULT_MAX_ALLOCS;
	g_malloc_calls = 0;
	g_free_calls = 0;
	g_fail_at = -1;
	g_chunk_read = -1;
	g_check_leaks = -1;
	g_in_hook = 0;
	g_audit_done = 0;
	g_exit_status = 0;
	g_env_initialized = 0;
	g_reclaim_cursor = 0;
	g_arena_stats_file[0] = '\0';
	dt_unlock();
}

void dt_harness_get_counters(int *out_malloc_calls, int *out_free_calls,
			     size_t *out_active_blocks,
			     size_t *out_active_bytes)
{
	size_t active_blocks = 0;
	size_t active_bytes = 0;
	dt_lock();
	for (size_t b = 0; b < DT_HASH_BUCKETS; b++) {
		for (t_alloc_node *cur = g_buckets[b]; cur != NULL;
		     cur = cur->next) {
			if (cur->active) {
				active_blocks++;
				active_bytes += cur->size;
			}
		}
	}
	if (out_malloc_calls)
		*out_malloc_calls = g_malloc_calls;
	if (out_free_calls)
		*out_free_calls = g_free_calls;
	dt_unlock();
	if (out_active_blocks)
		*out_active_blocks = active_blocks;
	if (out_active_bytes)
		*out_active_bytes = active_bytes;
}

void dt_harness_set_in_hook(int in_hook)
{
	g_in_hook = in_hook;
}

static size_t dt_hash_ptr(const void *p)
{
	uintptr_t v = (uintptr_t)p;
	v = (v >> 4) ^ (v >> 16);
	return (size_t)(v & (DT_HASH_BUCKETS - 1));
}

static const char *dt_scan_envp(char *const *envp, const char *key, char *buf,
				size_t cap)
{
	if (!envp || !key || !*key || !buf || cap == 0)
		return (NULL);
	size_t key_len = strlen(key);
	for (size_t i = 0; envp[i] != NULL; i++) {
		const char *entry = envp[i];
		if (strncmp(entry, key, key_len) == 0 &&
		    entry[key_len] == '=') {
			size_t copy_len = strlen(entry + key_len + 1);
			if (copy_len >= cap)
				copy_len = cap - 1;
			memcpy(buf, entry + key_len + 1, copy_len);
			buf[copy_len] = '\0';
			return (buf);
		}
	}
	return (NULL);
}

static const char *dt_proc_environ_get(const char *key, char *buf, size_t cap)
{
	if (!key || !*key || !buf || cap == 0)
		return (NULL);
#ifdef __APPLE__
	/* macOS lacks /proc/self/environ; scan _NSGetEnviron() without heap
	 * allocation. */
	return (dt_scan_envp(*_NSGetEnviron(), key, buf, cap));
#else
#ifdef __linux__
	int fd = open("/proc/self/environ", O_RDONLY);
	if (fd >= 0) {
		size_t key_len = strlen(key);
		char chunk[512];
		size_t k_idx = 0;
		int match = 1;
		int in_value = 0;
		size_t v_idx = 0;
		ssize_t n;
		while ((n = __real_read(fd, chunk, sizeof(chunk))) > 0) {
			for (ssize_t i = 0; i < n; i++) {
				char ch = chunk[i];
				if (ch == '\0') {
					if (in_value && match) {
						buf[v_idx] = '\0';
						close(fd);
						return (buf);
					}
					k_idx = 0;
					match = 1;
					in_value = 0;
					v_idx = 0;
					continue;
				}
				if (!in_value) {
					if (ch == '=') {
						if (k_idx != key_len)
							match = 0;
						in_value = 1;
					} else if (match) {
						if (k_idx < key_len &&
						    ch == key[k_idx]) {
							k_idx++;
						} else {
							match = 0;
						}
					}
				} else if (match) {
					if (v_idx + 1 < cap)
						buf[v_idx++] = ch;
				}
			}
		}
		close(fd);
		if (in_value && match) {
			buf[v_idx] = '\0';
			return (buf);
		}
		return (NULL);
	}
#endif
	extern char **environ;
	return (dt_scan_envp(environ, key, buf, cap));
#endif
}

static const char *dt_read_env_or_proc(const char *key, char *buf, size_t cap)
{
	const char *val = getenv(key);
	if (val)
		return (val);
	return (dt_proc_environ_get(key, buf, cap));
}

static void dt_init_env_locked(void)
{
	char env_buf[4096];
	dt_ensure_harness_arena_locked();
	if (g_env_initialized) {
#ifdef DT_UNIT_TEST_MODE
		if (g_fail_at <= 0) {
			const char *env_fail = getenv("DT_FAIL_MALLOC_AT");
			if (env_fail && *env_fail) {
				char *endp = NULL;
				int saved_errno = errno;
				errno = 0;
				long parsed = strtol(env_fail, &endp, 10);
				if (errno == 0 && endp != env_fail &&
				    *endp == '\0' && parsed > 0 &&
				    parsed <= INT_MAX) {
					g_malloc_calls = 0;
					g_fail_at = (int)parsed;
				}
				errno = saved_errno;
			}
		}
#endif
		return;
	}
	if (g_fail_at <= 0) {
		const char *env_fail = dt_read_env_or_proc(
		    "DT_FAIL_MALLOC_AT", env_buf, sizeof(env_buf));
		int new_fail = 0;
		if (env_fail && *env_fail) {
			char *endp = NULL;
			int saved_errno = errno;
			errno = 0;
			long parsed = strtol(env_fail, &endp, 10);
			if (errno == 0 && endp != env_fail && *endp == '\0' &&
			    parsed > 0 && parsed <= INT_MAX)
				new_fail = (int)parsed;
			errno = saved_errno;
		}
		if (new_fail > 0) {
			g_malloc_calls = 0;
			g_fail_at = new_fail;
		} else
			g_fail_at = 0;
	}
	if (g_chunk_read == -1) {
		const char *env_chunk = dt_read_env_or_proc(
		    "DT_CHUNK_READ", env_buf, sizeof(env_buf));
		g_chunk_read =
		    (env_chunk && strcmp(env_chunk, "1") == 0) ? 1 : 0;
	}
	if (g_check_leaks == -1) {
		const char *env_leaks = dt_read_env_or_proc(
		    "DT_CHECK_LEAKS", env_buf, sizeof(env_buf));
		g_check_leaks =
		    (env_leaks && strcmp(env_leaks, "1") == 0) ? 1 : 0;
		const char *env_max = dt_read_env_or_proc(
		    "DT_MAX_ALLOCS", env_buf, sizeof(env_buf));
		if (env_max && *env_max) {
			char *endp = NULL;
			int saved_errno = errno;
			errno = 0;
			long mv = strtol(env_max, &endp, 10);
			if (errno == 0 && endp != env_max && *endp == '\0' &&
			    mv > 0)
				g_max_allocs = (size_t)mv;
			errno = saved_errno;
		}
		const char *stats_env = dt_read_env_or_proc(
		    "DT_ARENA_STATS_FILE", env_buf, sizeof(env_buf));
		if (stats_env && *stats_env) {
			size_t stats_len = strlen(stats_env);

			if (stats_len < sizeof(g_arena_stats_file)) {
				memcpy(g_arena_stats_file, stats_env,
				       stats_len + 1);
			}
		}
	}
	g_env_initialized = 1;
#ifndef DT_UNIT_TEST_MODE
	unsetenv("DT_CHECK_LEAKS");
	unsetenv("DT_FAIL_MALLOC_AT");
	unsetenv("DT_CHUNK_READ");
	unsetenv("DT_MAX_ALLOCS");
	unsetenv("DT_ARENA_STATS_FILE");
	unsetenv("DT_ARENA_TELEMETRY_FD");
#endif
}

static void dt_audit_memory_leaks(void);

#if defined(__GLIBC__)
static void dt_on_exit_hook(int status, void *arg)
{
	(void)arg;
	g_exit_status = status;
	dt_audit_memory_leaks();
}
#else
static void dt_atexit_hook(void)
{
	dt_audit_memory_leaks();
}
#endif

__attribute__((constructor(101))) static void dt_constructor_init(void)
{
	int saved_errno = errno;
	dt_lock();
	g_in_hook = 1;
	dt_ensure_harness_arena_locked();
	dt_init_env_locked();
	g_in_hook = 0;
	dt_unlock();
#if defined(__GLIBC__)
	on_exit(dt_on_exit_hook, NULL);
#else
	atexit(dt_atexit_hook);
#endif
	errno = saved_errno;
}

static void dt_emit_arena_telemetry_locked(int leaked_blocks,
					   size_t leaked_bytes)
{
	const char *stats_file = g_arena_stats_file[0]
				     ? g_arena_stats_file
				     : getenv("DT_ARENA_STATS_FILE");
	if (!stats_file || !*stats_file || !g_harness_arena_ready)
		return;
	dt_arena_stats_t st;
	if (dt_arena_get_stats(&g_harness_arena, &st) != 0)
		return;
	char *json_line = dt_arena_sprintf(
	    &g_harness_arena,
	    "{\"regions_allocated\":%zu,\"active_regions\":%zu,\"reserved_"
	    "bytes\":%zu,"
	    "\"used_bytes\":%zu,\"peak_reserved_bytes\":%zu,\"peak_used_"
	    "bytes\":%zu,"
	    "\"total_allocations\":%zu,\"reused_regions\":%zu,\"allocation_"
	    "failures\":%zu,"
	    "\"reset_count\":%zu,\"rewind_count\":%zu,\"trim_count\":%zu,"
	    "\"student_malloc_calls\":%d,\"student_free_calls\":%d,"
	    "\"student_leaked_blocks\":%d,\"student_leaked_bytes\":%zu}\n",
	    st.regions_allocated, st.active_regions, st.reserved_bytes,
	    st.used_bytes, st.peak_reserved_bytes, st.peak_used_bytes,
	    st.total_allocations, st.reused_regions, st.allocation_failures,
	    st.reset_count, st.rewind_count, st.trim_count, g_malloc_calls,
	    g_free_calls, leaked_blocks, leaked_bytes);
	if (!json_line)
		return;
	int fd = open(stats_file, O_WRONLY | O_CREAT | O_APPEND, 0600);
	if (fd >= 0) {
		size_t len = strlen(json_line);
		ssize_t unused = write(fd, json_line, len);
		(void)unused;
		close(fd);
	}
}

static void dt_verify_redzone_locked(const t_alloc_node *node)
{
	if (!node || !node->user_ptr || !node->raw_ptr)
		return;
	const unsigned char *left_rz = (const unsigned char *)node->raw_ptr;
	for (size_t k = 0; k < DT_LEFT_REDZONE_SIZE; k++) {
		if (left_rz[k] != DT_LEFT_CANARY) {
			size_t sz = node->size;
			fprintf(stderr,
				"[REDZONE KO]: Heap buffer underflow (write at "
				"offset -%zu before malloc(%zu))!\n",
				DT_LEFT_REDZONE_SIZE - k, sz);
			dt_emit_arena_telemetry_locked(0, 0);
			g_in_hook = 0;
			dt_unlock();
			dt_terminate_with_code(43);
		}
	}
	const unsigned char *right_rz =
	    (const unsigned char *)node->user_ptr + node->size;
	for (size_t k = 0; k < DT_RIGHT_REDZONE_SIZE; k++) {
		if (right_rz[k] != DT_RIGHT_CANARY) {
			size_t sz = node->size;
			fprintf(
			    stderr,
			    "[REDZONE KO]: Heap buffer overflow (off-by-one "
			    "write at offset +%zu past malloc(%zu))!\n",
			    k, sz);
			dt_emit_arena_telemetry_locked(0, 0);
			g_in_hook = 0;
			dt_unlock();
			dt_terminate_with_code(43);
		}
	}
}

static t_alloc_node *dt_find_node_locked(const void *user_ptr)
{
	size_t idx = dt_hash_ptr(user_ptr);
	t_alloc_node *cur = g_buckets[idx];
	while (cur) {
		if (cur->user_ptr == user_ptr)
			return (cur);
		cur = cur->next;
	}
	return (NULL);
}

static size_t dt_reclaim_inactive_nodes_locked(size_t max_reclaim)
{
	size_t reclaimed = 0;
	for (size_t idx = 0; idx < DT_HASH_BUCKETS && reclaimed < max_reclaim;
	     idx++) {
		size_t b = (g_reclaim_cursor + idx) % DT_HASH_BUCKETS;
		t_alloc_node **link = &g_buckets[b];
		while (*link && reclaimed < max_reclaim) {
			t_alloc_node *cur = *link;
			if (!cur->active) {
				*link = cur->next;
				cur->user_ptr = NULL;
				cur->raw_ptr = NULL;
				cur->size = 0;
				cur->next = g_free_nodes;
				g_free_nodes = cur;
				if (g_inactive_nodes > 0)
					g_inactive_nodes--;
				reclaimed++;
			} else {
				link = &cur->next;
			}
		}
		if (reclaimed >= max_reclaim) {
			g_reclaim_cursor = (b + 1) % DT_HASH_BUCKETS;
			break;
		}
	}
	if (reclaimed < max_reclaim)
		g_reclaim_cursor = (g_reclaim_cursor + 1) % DT_HASH_BUCKETS;
	return (reclaimed);
}

static t_alloc_node *dt_acquire_node_locked(void *raw_to_free_on_fail)
{
	if (g_total_tracked >= g_max_allocs) {
		fprintf(stderr,
			"[TRACKING EXHAUSTED KO]: Allocation count exceeded "
			"limit (%zu)!\n",
			g_max_allocs);
		dt_emit_arena_telemetry_locked(0, 0);
		dt_unlock();
		__real_free(raw_to_free_on_fail);
		dt_terminate_with_code(45);
	}
	if (g_free_nodes) {
		t_alloc_node *n = g_free_nodes;
		g_free_nodes = n->next;
		g_total_tracked++;
		return (n);
	}
	/* Reclaim stale inactive nodes before growing arena slabs when churn
	 * accumulates */
	size_t retain_cap = (g_max_allocs < 4096U) ? g_max_allocs : 4096U;
	if (g_inactive_nodes >= retain_cap &&
	    dt_reclaim_inactive_nodes_locked(DT_SLAB_NODES) > 0 &&
	    g_free_nodes) {
		t_alloc_node *n = g_free_nodes;
		g_free_nodes = n->next;
		g_total_tracked++;
		return (n);
	}
	/* Allocate tracking slabs from the Harness mmap Arena first */
	dt_ensure_harness_arena_locked();
	t_alloc_node *slab = (t_alloc_node *)dt_arena_alloc_aligned(
	    &g_harness_arena, sizeof(t_alloc_node) * DT_SLAB_NODES,
	    _Alignof(t_alloc_node));
	if (slab) {
		for (size_t i = 1; i < DT_SLAB_NODES; i++) {
			slab[i].next = g_free_nodes;
			g_free_nodes = &slab[i];
		}
		g_total_tracked++;
		return (&slab[0]);
	}
	if (dt_reclaim_inactive_nodes_locked(DT_SLAB_NODES) > 0 &&
	    g_free_nodes) {
		t_alloc_node *n = g_free_nodes;
		g_free_nodes = n->next;
		g_total_tracked++;
		return (n);
	}
	/* Emergency static fallback pool if RLIMIT_AS prevents further mmap */
	if (g_static_used < DT_STATIC_POOL_NODES) {
		g_total_tracked++;
		return (&g_static_pool[g_static_used++]);
	}
	fprintf(stderr, "[TRACKING EXHAUSTED KO]: Out of memory allocating "
			"tracking slab in arena!\n");
	dt_emit_arena_telemetry_locked(0, 0);
	dt_unlock();
	__real_free(raw_to_free_on_fail);
	dt_terminate_with_code(45);
}

static void *dt_tracked_alloc(size_t size, int zero_fill)
{
	dt_lock();
	dt_init_env_locked();
	g_malloc_calls++;
	int call_no = g_malloc_calls;
	int fail_at = g_fail_at;
	dt_unlock();

	if (fail_at > 0 && call_no == fail_at)
		return (NULL);
	if (size > SIZE_MAX - (DT_LEFT_REDZONE_SIZE + DT_RIGHT_REDZONE_SIZE)) {
		errno = ENOMEM;
		return (NULL);
	}
	size_t total_raw = DT_LEFT_REDZONE_SIZE + size + DT_RIGHT_REDZONE_SIZE;
	void *raw = __real_malloc(total_raw);
	if (!raw)
		return (NULL);
	unsigned char *user = (unsigned char *)raw + DT_LEFT_REDZONE_SIZE;
	memset(raw, DT_LEFT_CANARY, DT_LEFT_REDZONE_SIZE);
	if (zero_fill && size > 0)
		memset(user, 0, size);
	memset(user + size, DT_RIGHT_CANARY, DT_RIGHT_REDZONE_SIZE);

	dt_lock();
	t_alloc_node *existing = dt_find_node_locked(user);
	if (existing) {
		if (!existing->active) {
			if (g_total_tracked >= g_max_allocs) {
				fprintf(stderr,
					"[TRACKING EXHAUSTED KO]: Allocation "
					"count exceeded limit (%zu)!\n",
					g_max_allocs);
				dt_emit_arena_telemetry_locked(0, 0);
				dt_unlock();
				__real_free(raw);
				dt_terminate_with_code(45);
			}
			g_total_tracked++;
			if (g_inactive_nodes > 0)
				g_inactive_nodes--;
		}
		existing->raw_ptr = raw;
		existing->size = size;
		existing->active = 1;
	} else {
		t_alloc_node *node = dt_acquire_node_locked(raw);
		size_t idx = dt_hash_ptr(user);
		node->user_ptr = user;
		node->raw_ptr = raw;
		node->size = size;
		node->active = 1;
		node->next = g_buckets[idx];
		g_buckets[idx] = node;
	}
	dt_unlock();
	return (user);
}

void *__wrap_malloc(size_t size)
{
	if (g_in_hook)
		return (__real_malloc(size));
	g_in_hook = 1;
	void *res = dt_tracked_alloc(size, 0);
	g_in_hook = 0;
	return (res);
}

void *__wrap_calloc(size_t nmemb, size_t size)
{
	if (g_in_hook)
		return (__real_calloc(nmemb, size));
	g_in_hook = 1;
	if (size != 0 && nmemb > SIZE_MAX / size) {
		errno = ENOMEM;
		g_in_hook = 0;
		return (NULL);
	}
	void *res = dt_tracked_alloc(nmemb * size, 1);
	g_in_hook = 0;
	return (res);
}

void __wrap_free(void *ptr)
{
	if (!ptr)
		return;
	if (g_in_hook) {
		__real_free(ptr);
		return;
	}
	g_in_hook = 1;
	dt_lock();
	dt_init_env_locked();
	if (g_harness_arena_ready && dt_arena_owns_ptr(&g_harness_arena, ptr)) {
		fprintf(stderr,
			"[ARENA OWNERSHIP KO]: Student attempted to free "
			"harness arena pointer %p!\n",
			ptr);
		dt_emit_arena_telemetry_locked(0, 0);
		dt_unlock();
		dt_terminate_with_code(44);
	}
	t_alloc_node *node = dt_find_node_locked(ptr);
	if (!node) {
		fprintf(stderr,
			"[INVALID FREE KO]: Attempted to free untracked or "
			"misaligned pointer %p!\n",
			ptr);
		dt_emit_arena_telemetry_locked(0, 0);
		dt_unlock();
		dt_terminate_with_code(44);
	}
	if (!node->active) {
		fprintf(stderr,
			"[DOUBLE FREE KO]: Attempted to free already-freed "
			"pointer %p!\n",
			ptr);
		dt_emit_arena_telemetry_locked(0, 0);
		dt_unlock();
		dt_terminate_with_code(6);
	}
	dt_verify_redzone_locked(node);
	node->active = 0;
	g_inactive_nodes++;
	if (g_total_tracked > 0)
		g_total_tracked--;
	g_free_calls++;
	void *raw_to_free = node->raw_ptr;
	node->raw_ptr = NULL;
	dt_unlock();
	g_in_hook = 0;
	__real_free(raw_to_free);
}

void *__wrap_realloc(void *ptr, size_t size)
{
	if (g_in_hook)
		return (__real_realloc(ptr, size));
	if (!ptr)
		return (__wrap_malloc(size));
	if (size == 0) {
		__wrap_free(ptr);
		return (NULL);
	}
	g_in_hook = 1;
	dt_lock();
	dt_init_env_locked();
	if (g_harness_arena_ready && dt_arena_owns_ptr(&g_harness_arena, ptr)) {
		fprintf(stderr,
			"[ARENA OWNERSHIP KO]: Student attempted to realloc "
			"harness arena pointer %p!\n",
			ptr);
		dt_emit_arena_telemetry_locked(0, 0);
		dt_unlock();
		dt_terminate_with_code(44);
	}
	t_alloc_node *old_node = dt_find_node_locked(ptr);
	if (!old_node || !old_node->active) {
		fprintf(stderr,
			"[INVALID FREE KO]: Attempted to realloc untracked or "
			"freed pointer %p!\n",
			ptr);
		dt_emit_arena_telemetry_locked(0, 0);
		dt_unlock();
		dt_terminate_with_code(44);
	}
	dt_verify_redzone_locked(old_node);
	size_t old_size = old_node->size;
	dt_unlock();

	void *new_user = dt_tracked_alloc(size, 0);
	if (!new_user) {
		g_in_hook = 0;
		return (NULL);
	}
	size_t copy_len = (old_size < size) ? old_size : size;
	if (copy_len > 0)
		memcpy(new_user, ptr, copy_len);

	dt_lock();
	old_node = dt_find_node_locked(ptr);
	void *old_raw = NULL;
	if (old_node && old_node->active) {
		old_node->active = 0;
		g_inactive_nodes++;
		if (g_total_tracked > 0)
			g_total_tracked--;
		g_free_calls++;
		old_raw = old_node->raw_ptr;
		old_node->raw_ptr = NULL;
	}
	dt_unlock();
	__real_free(old_raw);
	g_in_hook = 0;
	return (new_user);
}

void *__wrap_reallocarray(void *ptr, size_t nmemb, size_t size)
{
	if (size != 0 && nmemb > SIZE_MAX / size) {
		errno = ENOMEM;
		return (NULL);
	}
	if (g_in_hook)
		return (__real_realloc(ptr, nmemb * size));
	return (__wrap_realloc(ptr, nmemb * size));
}

char *__wrap_strdup(const char *s)
{
	if (g_in_hook)
		return (__real_strdup(s));
	if (!s)
		return (NULL);
	size_t len = strlen(s);
	char *copy = (char *)__wrap_malloc(len + 1);
	if (!copy)
		return (NULL);
	memcpy(copy, s, len + 1);
	return (copy);
}

char *__wrap_strndup(const char *s, size_t n)
{
	if (!s)
		return (NULL);
	size_t len = strnlen(s, n);
	if (g_in_hook) {
		char *raw = (char *)__real_malloc(len + 1);
		if (!raw)
			return (NULL);
		memcpy(raw, s, len);
		raw[len] = '\0';
		return (raw);
	}
	char *copy = (char *)__wrap_malloc(len + 1);
	if (!copy)
		return (NULL);
	memcpy(copy, s, len);
	copy[len] = '\0';
	return (copy);
}

ssize_t __wrap_read(int fd, void *buf, size_t count)
{
	dt_lock();
	dt_init_env_locked();
	int chunk_read = g_chunk_read;
	dt_unlock();
	if (chunk_read && count > 1)
		count = 1;
	return (__real_read(fd, buf, count));
}

size_t dt_get_alloc_size(void *ptr)
{
	dt_lock();
	t_alloc_node *node = dt_find_node_locked(ptr);
	size_t sz = (node && node->active) ? node->size : 0;
	dt_unlock();
	return (sz);
}

int dt_harness_is_fail_malloc_active(void)
{
	dt_lock();
	int active = (g_fail_at > 0);
	dt_unlock();
	return (active);
}

/**
 * dt_audit_memory_leaks() - Perform final redzone & leak audit at process exit.
 *
 * Verifies front/rear 16-byte redzone canaries across all active allocations
 * regardless of exit status, emits Arena-01 JSONL telemetry, and enforces
 * zero-leak termination (exit 42) when g_exit_status == 0 and DT_CHECK_LEAKS=1.
 *
 * Context: Process termination hook (__wrap_exit, __wrap__exit, destructor).
 * Return: None (terminates with 43 on redzone corruption or 42 on leak).
 */
static void dt_audit_memory_leaks(void)
{
	dt_lock();
	if (g_audit_done) {
		dt_unlock();
		return;
	}
	g_in_hook = 1;
	g_audit_done = 1;
	dt_init_env_locked();
	int leaked_blocks = 0;
	size_t leaked_bytes = 0;
	for (size_t b = 0; b < DT_HASH_BUCKETS; b++) {
		t_alloc_node *cur = g_buckets[b];
		while (cur) {
			if (cur->active) {
				dt_verify_redzone_locked(cur);
				leaked_blocks++;
				leaked_bytes += cur->size;
			}
			cur = cur->next;
		}
	}
	dt_emit_arena_telemetry_locked(leaked_blocks, leaked_bytes);
	if (g_harness_arena_ready) {
		dt_arena_destroy(&g_harness_arena);
		g_harness_arena_ready = 0;
	}
	int fail_leak =
	    (g_exit_status == 0 && g_check_leaks && leaked_blocks > 0);
	g_in_hook = 0;
	dt_unlock();
	if (fail_leak) {
		fprintf(stderr,
			"[LEAK KO]: Memory leak detected: %d unfreed block(s) "
			"(%zu bytes total)!\n",
			leaked_blocks, leaked_bytes);
		dt_terminate_with_code(42);
	}
}

void dt_harness_audit_leaks_now(void)
{
	dt_audit_memory_leaks();
}

void __wrap_exit(int status)
{
	g_exit_status = status;
	dt_audit_memory_leaks();
	__real_exit(status);
}

void __wrap__exit(int status)
{
	g_exit_status = status;
	dt_audit_memory_leaks();
	__real__exit(status);
}

void __wrap__Exit(int status)
{
	g_exit_status = status;
	dt_audit_memory_leaks();
	__real__Exit(status);
}

#ifndef DT_UNIT_TEST_MODE
__attribute__((destructor)) static void dt_destructor_audit(void)
{
	dt_audit_memory_leaks();
}
#endif

#if defined(__APPLE__) && defined(DT_DARWIN_INTERPOSE)
typedef struct s_dt_interpose {
	const void *replacement;
	const void *replacee;
} t_dt_interpose;

#define DT_INTERPOSE_ENTRY(_rep, _orig)                                        \
	__attribute__((                                                        \
	    used, section("__DATA,__interpose"))) static const t_dt_interpose  \
	    dt_interpose_slot_##_orig = {(const void *)(_rep),                 \
					 (const void *)(_orig)}

DT_INTERPOSE_ENTRY(__wrap_malloc, malloc);
DT_INTERPOSE_ENTRY(__wrap_calloc, calloc);
DT_INTERPOSE_ENTRY(__wrap_realloc, realloc);
DT_INTERPOSE_ENTRY(__wrap_free, free);
DT_INTERPOSE_ENTRY(__wrap_strdup, strdup);
DT_INTERPOSE_ENTRY(__wrap_strndup, strndup);
DT_INTERPOSE_ENTRY(__wrap_read, read);
DT_INTERPOSE_ENTRY(__wrap_exit, exit);
DT_INTERPOSE_ENTRY(__wrap__exit, _exit);
DT_INTERPOSE_ENTRY(__wrap__Exit, _Exit);
#endif

#endif
