/* C side of the Protea interoperability demo.
 *
 * Protea does not compile C; build.sh turns this file into GNU Assembly with
 * `cc -S` and interop.p imports the resulting .s. No libc calls are allowed
 * here, because the Protea driver links with ld and adds no C runtime.
 */

long c_add(long left, long right) {
    return left + right;
}

/* Write "c" into a caller-owned buffer and return the byte count. */
long c_fill(unsigned char *buffer, long capacity) {
    if (buffer == 0 || capacity < 1) {
        return 0;
    }
    buffer[0] = 'c';
    return 1;
}
