#include "textflag.h"

#define SYS_fcntl 72
#define F_GETFD 1

TEXT ·entry(SB),NOSPLIT|NOFRAME,$0
	MOVL	$SYS_fcntl, AX
	MOVL	$1, DI
	MOVL	$F_GETFD, SI
	SYSCALL
	MOVQ	AX, ·stdoutState(SB)
	JMP	_rt0_amd64_linux(SB)
