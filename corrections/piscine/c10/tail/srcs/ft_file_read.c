/* ************************************************************************** */
/*                                                                            */
/*                                                        :::      ::::::::   */
/*   ft_readfile.c                                      :+:      :+:    :+:   */
/*                                                    +:+ +:+         +:+     */
/*   By: ybayart <marvin@42.fr>                     +#+  +:+       +#+        */
/*                                                +#+#+#+#+#+   +#+           */
/*   Created: 2019/08/13 14:57:20 by ybayart           #+#    #+#             */
/*   Updated: 2019/08/16 10:33:45 by ybayart          ###   ########.fr       */
/*                                                                            */
/* ************************************************************************** */

#include "../includes/ft.h"

int	ft_file_count(char *filepath)
{
	int		file;
	int		size;
	int		sizetot;
	char	buf[__BUFF];

	file = open(filepath, O_RDONLY);
	if (file != -1)
	{
		sizetot = 0;
		size = read(file, buf, __BUFF);
		while (size > 0)
		{
			sizetot += size;
			size = read(file, buf, __BUFF);
		}
		close(file);
		return (sizetot);
	}
	return (-1);
}

static void	drain_and_close(int file, int bufsize, char *buf, int i)
{
	while (++i < __BUFF && i < bufsize)
		ft_putchar(buf[i], 1);
	bufsize = read(file, buf, __BUFF);
	while (bufsize > 0)
	{
		ft_putstr_buf(buf, bufsize);
		bufsize = read(file, buf, __BUFF);
	}
	close(file);
}

void	ft_file_get(char *filepath, int sizetot, int size)
{
	int		i;
	int		bufsize;
	int		file;
	char	buf[__BUFF];

	file = open(filepath, O_RDONLY);
	if (file < 0)
		return ;
	i = 0;
	bufsize = read(file, buf, __BUFF);
	while (bufsize > 0 && ((i + 1) * __BUFF < sizetot - size))
	{
		i++;
		bufsize = read(file, buf, __BUFF);
	}
	if (size >= sizetot)
		i = -1;
	else
		i = (sizetot - size) - (i * __BUFF) - 1;
	drain_and_close(file, bufsize, buf, i);
}
