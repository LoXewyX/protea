; Immediate process termination for Linux x86-64.
; void protea_process_exit(i64 status)
global protea_process_exit
section .text
protea_process_exit:
    mov eax, 60
    syscall
    ud2
