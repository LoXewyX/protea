// C++ side of the Protea interoperability demo.
//
// build.sh compiles this to GNU Assembly with -fno-exceptions -fno-rtti, so no
// libstdc++ runtime is required. Exported symbols need C linkage, and only
// scalars/pointers may cross the boundary: std::string, iostreams, templates
// instantiated in the header, and anything that throws are out of bounds for
// this ABI.

extern "C" double cpp_scale(double value, double factor) {
    return value * factor;
}

extern "C" long cpp_mix(long value, double factor) {
    // One GP argument and one SSE argument, returning a GP value.
    return static_cast<long>(static_cast<double>(value) * factor);
}
