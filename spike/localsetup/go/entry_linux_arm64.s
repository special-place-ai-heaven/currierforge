#include "textflag.h"

#define SYS_fcntl 25
#define F_GETFD 1

TEXT ·entry(SB),NOSPLIT|NOFRAME,$0
	MOVD	$1, R0
	MOVD	$F_GETFD, R1
	MOVD	$SYS_fcntl, R8
	SVC
	MOVD	R0, ·stdoutState(SB)
	JMP	_rt0_arm64_linux(SB)
