	.file	"c_float.c"
	.text
	.p2align 4
	.globl	c_scale
	.type	c_scale, @function
c_scale:
	mulsd	%xmm1, %xmm0
	ret
	.size	c_scale, .-c_scale
	.ident	"GCC: (Debian 14.2.0-19) 14.2.0"
	.section	.note.GNU-stack,"",@progbits
