#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#ifdef __linux__
#include <sys/prctl.h>
#endif
#include <sys/wait.h>
#include <unistd.h>

static volatile sig_atomic_t g_abort_req = 0;
static volatile sig_atomic_t g_child_pid = 0;

/*
** Forward SIGUSR1 timeouts directly to the supervised child process group so
** detached descendants in the same subtree terminate before reaping begins.
*/
static void on_usr1(int sig)
{
	(void)sig;
	g_abort_req = 1;
	if (g_child_pid > 1) {
		kill(-(pid_t)g_child_pid, SIGKILL);
		kill((pid_t)g_child_pid, SIGKILL);
	}
}

/* Write the full buffer despite EINTR/short pipe writes so status frames never
 * truncate. */
static void write_all_fd(int fd, const void *buf, size_t len)
{
	const unsigned char *p;
	size_t off;

	p = (const unsigned char *)buf;
	off = 0;
	while (off < len) {
		ssize_t nw;

		nw = write(fd, p + off, len - off);
		if (nw < 0) {
			if (errno == EINTR)
				continue;
			break;
		}
		off += (size_t)nw;
	}
}

/* Validate integer strings via strtol so malformed IDs or FDs fail safely. */
static int parse_positive_int(const char *str, int min_val)
{
	char *endp;
	long val;

	if (str == NULL || str[0] == '\0')
		return (-1);
	errno = 0;
	endp = NULL;
	val = strtol(str, &endp, 10);
	if (errno != 0 || endp == str || *endp != '\0')
		return (-1);
	if (val < (long)min_val || val > (long)INT_MAX)
		return (-1);
	return ((int)val);
}

#ifdef __linux__

/*
** Walk /proc/<self>/task/<self>/children to terminate and reap any setsid()
** descendants reparented to this subreaper when PID namespaces are absent.
*/
static int sweep_linux_subreaper_children(pid_t self_pid)
{
	char path[128];
	char buf[4096];
	int killed_any;
	int pass;

	killed_any = 0;
	snprintf(path, sizeof(path), "/proc/%d/task/%d/children", (int)self_pid,
		 (int)self_pid);
	for (pass = 0; pass < 8; pass++) {
		int fd;
		ssize_t nr;
		int found;
		char *save;
		char *tok;

		fd = open(path, O_RDONLY | O_CLOEXEC);
		if (fd < 0)
			break;
		nr = read(fd, buf, sizeof(buf) - 1);
		close(fd);
		if (nr <= 0)
			break;
		buf[nr] = '\0';
		found = 0;
		save = NULL;
		tok = strtok_r(buf, " \t\n", &save);
		while (tok != NULL) {
			pid_t cid;

			cid = (pid_t)parse_positive_int(tok, 2);
			if (cid > 1) {
				found = 1;
				killed_any = 1;
				kill(-cid, SIGKILL);
				kill(cid, SIGKILL);
			}
			tok = strtok_r(NULL, " \t\n", &save);
		}
		while (waitpid(-1, NULL, WNOHANG) > 0)
			killed_any = 1;
		if (!found)
			break;
	}
	while (waitpid(-1, NULL, 0) > 0)
		killed_any = 1;
	return (killed_any);
}

#endif

/* Re-raise fatal target signals cleanly so Python waitpid() reports exact -sig.
 */
static void reraise_signal(int sig)
{
	sigset_t set;

	if (sig <= 0)
		_exit(1);
	sigemptyset(&set);
	sigaddset(&set, sig);
	sigprocmask(SIG_UNBLOCK, &set, NULL);
	signal(sig, SIG_DFL);
	kill(getpid(), sig);
	_exit(128 + sig);
}

/*
** Act as PID 1 inside a new PID namespace so every setsid()/double-fork
** descendant stays confined and dies atomically when the worker exits.
*/
static void run_pid_ns_init(int sp[2], char **target_argv)
{
	int ep[2];
	pid_t w;
	unsigned char exec_err;
	int st;
	unsigned char msg[3];

	if (pipe(ep) != 0) {
		msg[0] = 2;
		msg[1] = (unsigned char)(errno & 0xFF);
		msg[2] = 0;
		write_all_fd(sp[1], msg, sizeof(msg));
		close(sp[1]);
		_exit(127);
	}
	fcntl(ep[0], F_SETFD, FD_CLOEXEC);
	fcntl(ep[1], F_SETFD, FD_CLOEXEC);
	w = fork();
	if (w < 0) {
		msg[0] = 2;
		msg[1] = (unsigned char)(errno & 0xFF);
		msg[2] = 0;
		write_all_fd(sp[1], msg, sizeof(msg));
		close(ep[0]);
		close(ep[1]);
		close(sp[1]);
		_exit(127);
	}
	if (w == 0) {
		unsigned char err_byte;

		close(sp[0]);
		close(sp[1]);
		close(ep[0]);
		execvp(target_argv[0], target_argv);
		err_byte = (unsigned char)(errno & 0xFF);
		write_all_fd(ep[1], &err_byte, 1);
		close(ep[1]);
		_exit(127);
	}
	close(ep[1]);
	close(0);
	close(1);
	close(2);
	exec_err = 0;
	if (read(ep[0], &exec_err, 1) == 1) {
		close(ep[0]);
		while (waitpid(w, &st, 0) < 0 && errno == EINTR)
			;
		msg[0] = 2;
		msg[1] = exec_err;
		msg[2] = 0;
		write_all_fd(sp[1], msg, sizeof(msg));
		close(sp[1]);
		_exit(127);
	}
	close(ep[0]);
	st = 0;
	while (waitpid(w, &st, 0) < 0 && errno == EINTR)
		;
	msg[0] = 0;
	msg[1] = 0;
	msg[2] = (kill(-1, SIGKILL) == 0) ? 1 : 0;
	while (waitpid(-1, NULL, 0) > 0)
		msg[2] = 1;
	if (WIFSIGNALED(st)) {
		msg[0] = 1;
		msg[1] = (unsigned char)WTERMSIG(st);
	} else if (WIFEXITED(st)) {
		msg[0] = 0;
		msg[1] = (unsigned char)WEXITSTATUS(st);
	}
	write_all_fd(sp[1], msg, sizeof(msg));
	close(sp[1]);
	_exit(0);
}

/*
** Parse the optional DT_SUBREAPER_FD control descriptor and enforce FD_CLOEXEC
** so supervised student executables never inherit supervisor pipes across exec.
*/
static int consume_control_fd(void)
{
	const char *fd_env;
	int leak_fd;

	leak_fd = -1;
	fd_env = getenv("DT_SUBREAPER_FD");
	if (fd_env != NULL && fd_env[0] != '\0') {
		leak_fd = parse_positive_int(fd_env, 3);
		if (leak_fd >= 3) {
			int fl;

			fl = fcntl(leak_fd, F_GETFD);
			if (fl >= 0)
				fcntl(leak_fd, F_SETFD, fl | FD_CLOEXEC);
		} else
			leak_fd = -1;
		unsetenv("DT_SUBREAPER_FD");
	}
	return (leak_fd);
}

int main(int argc, char **argv)
{
	int leak_fd;
	int sp[2];
	sigset_t blk;
	sigset_t oldset;
	struct sigaction sa;
	pid_t p1;
	int st;
	unsigned char msg[3];
	ssize_t nr;
	int leaked;

	if (argc < 3 || strcmp(argv[1], "--") != 0)
		return (2);
	leak_fd = consume_control_fd();
#ifdef __linux__
	prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0);
#endif
	sigemptyset(&blk);
	sigaddset(&blk, SIGUSR1);
	sigprocmask(SIG_BLOCK, &blk, &oldset);
	memset(&sa, 0, sizeof(sa));
	sa.sa_handler = on_usr1;
	sigaction(SIGUSR1, &sa, NULL);
	if (pipe(sp) != 0)
		return (2);
	fcntl(sp[0], F_SETFD, FD_CLOEXEC);
	fcntl(sp[1], F_SETFD, FD_CLOEXEC);
	p1 = fork();
	if (p1 < 0)
		return (2);
	if (p1 == 0) {
		unsigned char err_msg[3];

		close(sp[0]);
		signal(SIGUSR1, SIG_DFL);
		sigprocmask(SIG_SETMASK, &oldset, NULL);
		if (getpid() == 1)
			run_pid_ns_init(sp, &argv[2]);
		execvp(argv[2], &argv[2]);
		err_msg[0] = 2;
		err_msg[1] = (unsigned char)(errno & 0xFF);
		err_msg[2] = 0;
		write_all_fd(sp[1], err_msg, sizeof(err_msg));
		close(sp[1]);
		_exit(127);
	}
	close(sp[1]);
	close(0);
	close(1);
	close(2);
	g_child_pid = (sig_atomic_t)p1;
	sigprocmask(SIG_SETMASK, &oldset, NULL);
	if (g_abort_req) {
		kill(-p1, SIGKILL);
		kill(p1, SIGKILL);
	}
	st = 0;
	while (waitpid(p1, &st, 0) < 0) {
		if (errno == EINTR && g_abort_req) {
			kill(-p1, SIGKILL);
			kill(p1, SIGKILL);
		} else if (errno != EINTR)
			break;
	}
	memset(msg, 0, sizeof(msg));
	nr = read(sp[0], msg, sizeof(msg));
	close(sp[0]);
	leaked = (nr == 3 && msg[2] != 0) ? 1 : 0;
#ifdef __linux__
	if (sweep_linux_subreaper_children(getpid()))
		leaked = 1;
#endif
	if (leak_fd >= 3) {
		if (nr == 3 && msg[0] == 2) {
			char ebuf[32];
			int elen;

			elen =
			    snprintf(ebuf, sizeof(ebuf), "E:%d\n", (int)msg[1]);
			if (elen > 0)
				write_all_fd(leak_fd, ebuf, (size_t)elen);
			close(leak_fd);
			return (127);
		}
		if (leaked)
			write_all_fd(leak_fd, "L\n", 2);
		close(leak_fd);
	}
	if (nr == 3) {
		if (msg[0] == 1)
			reraise_signal((int)msg[1]);
		return ((int)msg[1]);
	}
	if (WIFSIGNALED(st))
		reraise_signal(WTERMSIG(st));
	return (WIFEXITED(st) ? WEXITSTATUS(st) : 1);
}
