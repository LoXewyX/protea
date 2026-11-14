	.file	"c_math.c"
	.text
	.p2align 4
	.globl	c_add_i32
	.type	c_add_i32, @function
c_add_i32:
	leal	(%rdi,%rsi), %eax
	ret
	.size	c_add_i32, .-c_add_i32
	.ident	"GCC: (Debian 14.2.0-19) 14.2.0"
	.section	.note.GNU-stack,"",@progbits
