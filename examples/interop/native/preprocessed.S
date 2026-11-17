/* Preprocessed GNU Assembly imported by interop.p.
 *
 * The upper-case .S suffix is assembled with the C preprocessor, so #define
 * and #if work here. Protea functions declared with `extern "C" fn` use the
 * System V AMD64 ABI, which is exactly what this file exports.
 */

#define TAG_BASE 40
#define TAG_BUMP 2

    .text
    .globl asm_tag
    .type asm_tag, @function
asm_tag:
    movq $TAG_BASE, %rax
#if defined(TAG_BUMP)
    addq $TAG_BUMP, %rax
#endif
    ret
    .size asm_tag, .-asm_tag

    .section .note.GNU-stack,"",@progbits
