// C shim around libm, exported to Protea as assembly.
//
// The Protea driver links with `ld` and adds no C runtime, so a symbol from
// libm is undefined unless the final link passes `-lm` (and `-lc`, because
// glibc's libm is a shared object that needs the C runtime). `link.py` does
// that link by hand; see RESULTS.md.
#include <math.h>

double c_sin(double x) { return sin(x); }
double c_sqrt(double x) { return sqrt(x); }

// Baseline: the body is the identity, so what remains is the call itself.
double c_noop(double x) { return x; }
