# std::map dynamic insertion and lookup

1000 integer members, 20 rounds, pinned to CPU 0.

- insert: 47 ms per 1000 members
- lookup: 48 ms per 1000 members

Map rebuilds the JSON object on every mutation, so insertion is O(n^2) overall for N members. Suitable for small canonical JSON objects; use std::hashset for O(1) expected membership.