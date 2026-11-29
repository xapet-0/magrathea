/* ************************************************************************** */
/*                                                                            */
/*                                                        :::      ::::::::   */
/*   gest_args.c                                        :+:      :+:    :+:   */
/*                                                    +:+ +:+         +:+     */
/*   By: ybayart <marvin@42.fr>                     +#+  +:+       +#+        */
/*                                                +#+#+#+#+#+   +#+           */
/*   Created: 2019/08/14 13:23:15 by ybayart           #+#    #+#             */
/*   Updated: 2019/08/16 10:32:12 by ybayart          ###   ########.fr       */
/*                                                                            */
/* ************************************************************************** */

#include "../includes/ft.h"

void	free_dup_args(char **args)
{
	int	i;

	if (!args)
		return ;
	i = 1;
	while (args[i])
	{
		free(args[i]);
		i++;
	}
	free(args);
}

static char	**run_stdin_fallback(int size, char **argv)
{
	char	**args;

	args = malloc(sizeof(char *) * 2);
	if (args == NULL)
		return (0);
	args[0] = argv[0];
	args[1] = "stdin";
	no_args_stdin(size, args);
	free(args);
	return (0);
}

char	**two_args(int *argc, char **argv, int *octet)
{
	int		i;
	char	**args;

	*octet = 0;
	i = 1;
	while (argv[1][++i] && argv[1][i] >= '0' && argv[1][i] <= '9')
		*octet = *octet * 10 + (argv[1][i] - '0');
	if (*argc <= 2)
		return (run_stdin_fallback(*octet, argv));
	args = malloc(sizeof(char *) * *argc);
	if (args == NULL)
		return (0);
	args[0] = argv[0];
	i = 1;
	while (++i < *argc)
		args[i - 1] = ft_strdup(argv[i]);
	args[i - 1] = 0;
	*argc += 1;
	return (args);
}

char	**three_args(int argc, char **argv, int octet)
{
	int		i;
	char	**args;

	if (argc <= 3)
		return (run_stdin_fallback(octet, argv));
	args = malloc(sizeof(char *) * (argc - 1));
	if (args == NULL)
		return (0);
	args[0] = argv[0];
	i = 2;
	while (++i < argc)
		args[i - 2] = ft_strdup(argv[i]);
	args[i - 2] = 0;
	return (args);
}

void	gest_args(int argc, char **argv)
{
	int		octet;
	char	**args;

	args = 0;
	octet = -1;
	if (argc == 1 || argv[1][0] != '-' || argv[1][1] != 'c')
		no_args(argv);
	else if (argc == 2)
		print_help(argv[0]);
	else if (argv[1][2] != '\0')
		args = two_args(&argc, argv, &octet);
	else if (ft_atoi(argv[2]) != -1)
	{
		octet = ft_atoi(argv[2]);
		args = three_args(argc, argv, octet);
	}
	else
		print_illegal(argv[0], argv[2]);
	if (args != 0)
	{
		print_file(argc, args, octet);
		free_dup_args(args);
	}
}
