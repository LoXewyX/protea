default rel

extern process_exit
extern io_flush

global protea_process_exit

protea_process_exit:
    push rdi
    call io_flush
    pop rdi
    jmp process_exit
