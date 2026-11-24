# Memory model

Protea uses static pools and explicit arenas. There is no garbage collector.
Dynamic arrays grow in a static pool; arenas provide bump allocation.

See `docs/api-reference.md` for allocator details.