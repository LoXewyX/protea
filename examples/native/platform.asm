; Example imported assembly module. The caller declares the ABI explicitly.
default rel
section .text
global target_arch_tag
target_arch_tag:
    mov eax, 64
    ret
