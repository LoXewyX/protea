	.file	"c_point.c"
	.text
	.p2align 4
	.globl	point_is_right_of_origin
	.type	point_is_right_of_origin, @function
point_is_right_of_origin:
	movl	(%rdi), %edx
	xorl	%eax, %eax
	testl	%edx, %edx
	jle	.L1
	movsd	8(%rdi), %xmm1
	pxor	%xmm0, %xmm0
	xorl	%eax, %eax
	comisd	%xmm0, %xmm1
	seta	%al
.L1:
	ret
	.size	point_is_right_of_origin, .-point_is_right_of_origin
	.ident	"GCC: (Debian 14.2.0-19) 14.2.0"
	.section	.note.GNU-stack,"",@progbits
