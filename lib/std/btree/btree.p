// Ordered string-to-i64 maps: a B-tree of order 8, in the style of the other
// std containers.
//
// Import with `use std::btree;`. A `BTree` keeps its keys sorted:
//
//   * `set`, `get`, `get_or`, `has` and `remove` take O(log n) comparisons;
//   * keys are copied into an arena owned by the tree, so an insertion does not
//     allocate one object per member outside the tree;
//   * nodes and key bytes live in 64 KiB arena chunks. A full chunk is linked
//     to the next one, so growing the tree never copies existing nodes.
//
// Removal marks the slot deleted instead of rebalancing: the tree keeps its
// shape and a later `set` of the same key revives the slot. That keeps remove
// O(log n) and makes the arena the only thing that has to be reclaimed.
//
// A `BTree` owns raw memory and must be released with `free`. The handle is an
// ordinary value (raw pointers and a counter), so it can be returned, stored
// and passed by reference.
//
// Ordered iteration walks the keys in byte order with a cursor:
//
//   var cursor: Cursor = btree::first(&tree);
//   while cursor.valid {
//       io::println(cursor.key, " ", cursor.value);
//       btree::advance(&tree, &mut cursor);
//   }
//
// `first` seeks the smallest live key and `advance` moves to the next one, in
// O(log n) comparisons per step and without allocating. The key is a view of
// the tree's arena, so it stays valid until the tree is freed or cleared.
//
// This is the ordered-map counterpart of `std::hashmap`, not a JSON container.
// Use `std::map` when the map itself has to be a JSON document.

use std::arena;
use std::string;

// Order 8: at most seven keys and eight children per node. A split moves the
// middle key up, leaving three keys on each side.
const MAX_KEYS: i64 = 7;
const MIDDLE: i64 = 3;

// Node layout, in 8-byte words:
//
//   [0]                 leaf flag
//   [1]                 key count
//   [2 .. 2 + 7]         key pointers
//   [9 .. 15]            key lengths
//   [16 .. 22]           i64 values
//   [23 .. 29]           deleted flags
//   [30 .. 37]           child pointers
//
// Keeping every region at a fixed offset means a node is one allocation and a
// lookup never has to chase a per-key descriptor.
// Offsets are written out because module constants require literal
// initializers.
const KEY_POINTERS: i64 = 2;
const KEY_LENGTHS: i64 = 9;
const VALUES: i64 = 16;
const DELETED: i64 = 23;
const CHILDREN: i64 = 30;
const NODE_BYTES: i64 = 304;

const CHUNK_BYTES: i64 = 65536;

pub type BTree {
    arena: *u8,
    root: *u8,
    count: i64,
}

// A position in key order. `key` is a view of the tree's arena; `valid` is
// false once iteration has passed the largest live key.
pub type Cursor {
    pub key: &str,
    pub value: i64,
    pub valid: bool,
}

fn empty_tree() -> BTree {
    ret BTree {
        arena: null,
        root: null,
        count: 0,
    };
}

pub fn new() -> BTree {
    ret empty_tree();
}

pub fn len(target: &BTree) -> i64 {
    ret target.count;
}

@unsafe
fn words_of(node: *u8) -> *i64 {
    ret node as *i64;
}

@unsafe
fn is_leaf(node: *u8) -> bool {
    ret (node as *i64)[0] != 0;
}

@unsafe
fn node_count(node: *u8) -> i64 {
    ret (node as *i64)[1];
}

@unsafe
fn key_pointer(node: *u8, index: i64) -> *u8 {
    ret (node as *i64)[KEY_POINTERS + index] as *u8;
}

@unsafe
fn key_length(node: *u8, index: i64) -> i64 {
    ret (node as *i64)[KEY_LENGTHS + index];
}

@unsafe
fn node_value(node: *u8, index: i64) -> i64 {
    ret (node as *i64)[VALUES + index];
}

@unsafe
fn key_deleted(node: *u8, index: i64) -> bool {
    ret (node as *i64)[DELETED + index] != 0;
}

@unsafe
fn mark_deleted(node: *u8, index: i64, deleted: bool) {
    var flag: i64 = 0;
    if deleted {
        flag = 1;
    }
    (node as *i64)[DELETED + index] = flag;
}

@unsafe
fn child_at(node: *u8, index: i64) -> *u8 {
    ret (node as *i64)[CHILDREN + index] as *u8;
}

@unsafe
fn set_child(node: *u8, index: i64, child: *u8) {
    (node as *i64)[CHILDREN + index] = child as i64;
}

// Lexicographic comparison of the stored key at `index` with `key`: -1, 0, 1.
@unsafe
fn compare_key(node: *u8, index: i64, key: &str) -> i64 {
    let left: *u8 = key_pointer(node, index);
    let left_length: i64 = key_length(node, index);
    let right: *u8 = key.as_ptr() as *u8;
    let right_length: i64 = key.byte_len();
    var limit: i64 = left_length;
    if right_length < limit {
        limit = right_length;
    }
    var position: i64 = 0;
    while position < limit {
        let a: i64 = left[position] as i64;
        let b: i64 = right[position] as i64;
        if a < b {
            ret -1;
        }
        if a > b {
            ret 1;
        }
        position += 1;
    }
    if left_length < right_length {
        ret -1;
    }
    if left_length > right_length {
        ret 1;
    }
    ret 0;
}

// Lexicographic comparison of the first `limit` bytes of two non-null keys.
@unsafe
@nonnull
fn compare_prefix(left: *u8, right: *u8, limit: i64) -> i64 {
    var position: i64 = 0;
    while position < limit {
        let a: i64 = left[position] as i64;
        let b: i64 = right[position] as i64;
        if a < b {
            ret -1;
        }
        if a > b {
            ret 1;
        }
        position += 1;
    }
    ret 0;
}

// First key greater than or equal to `key`, and whether it equals `key`.
//
// The comparison of the last candidate is folded into the search: the final
// `low` is the position that last set `high`, so the sign recorded there is the
// sign of the key the caller is about to read. That removes one key comparison
// per level from `get`, `set` and `remove`, which is a call plus a byte loop.
@unsafe
fn lower_bound(node: *u8, key: &str) -> (i64, bool) {
    let right: *u8 = key.as_ptr() as *u8;
    let right_length: i64 = key.byte_len();
    var low: i64 = 0;
    var high: i64 = node_count(node);
    var equal: bool = false;
    while low < high {
        let middle: i64 = (low + high) / 2;
        let left: *u8 = key_pointer(node, middle);
        let left_length: i64 = key_length(node, middle);
        var limit: i64 = left_length;
        if right_length < limit {
            limit = right_length;
        }
        var order: i64 = compare_prefix(left, right, limit);
        if order == 0 {
            if left_length < right_length {
                order = -1;
            } else if left_length > right_length {
                order = 1;
            }
        }
        if order < 0 {
            low = middle + 1;
        } else {
            high = middle;
            equal = order == 0;
        }
    }
    ret low, equal;
}

// First key strictly greater than `key`.
@unsafe
fn upper_bound(node: *u8, key: &str) -> i64 {
    var low: i64 = 0;
    var high: i64 = node_count(node);
    while low < high {
        let middle: i64 = (low + high) / 2;
        if compare_key(node, middle, key) <= 0 {
            low = middle + 1;
        } else {
            high = middle;
        }
    }
    ret low;
}

// Allocate `size` bytes from the current chunk, linking a fresh chunk when the
// current one is full. The first word of a chunk's data holds the previous
// chunk handle, so `free` can walk the chain.
@unsafe
fn allocate(target: &mut BTree, size: i64, alignment: i64) -> *u8 {
    var amount: i64 = size;
    if amount < 1 {
        amount = 1;
    }
    if target.arena == null {
        let chunk: *u8 = arena::new(CHUNK_BYTES);
        if chunk == null {
            ret null;
        }
        let header: *i64 = arena::alloc(chunk, 8, 8) as *i64;
        if header == null {
            arena::free(chunk);
            ret null;
        }
        header[0] = 0;
        target.arena = chunk;
    }
    let first: *u8 = arena::alloc(target.arena, amount, alignment);
    if first != null {
        ret first;
    }

    let previous: *u8 = target.arena;
    var capacity: i64 = CHUNK_BYTES;
    if amount + 16 > capacity {
        capacity = amount + 16;
    }
    let next: *u8 = arena::new(capacity);
    if next == null {
        ret null;
    }
    let next_header: *i64 = arena::alloc(next, 8, 8) as *i64;
    if next_header == null {
        arena::free(next);
        ret null;
    }
    next_header[0] = previous as i64;
    let allocated: *u8 = arena::alloc(next, amount, alignment);
    if allocated == null {
        arena::free(next);
        ret null;
    }
    target.arena = next;
    ret allocated;
}

@unsafe
fn new_node(target: &mut BTree, leaf: bool) -> *u8 {
    let node: *u8 = allocate(target, NODE_BYTES, 8);
    if node == null {
        ret null;
    }
    var flag: i64 = 0;
    if leaf {
        flag = 1;
    }
    let words: *i64 = node as *i64;
    words[0] = flag;
    words[1] = 0;
    ret node;
}

@unsafe
fn store_key(target: &mut BTree, key: &str) -> *u8 {
    let length: i64 = key.byte_len();
    let destination: *u8 = allocate(target, length, 1);
    if destination == null {
        ret null;
    }
    let source: *u8 = key.as_ptr() as *u8;
    var position: i64 = 0;
    while position < length {
        destination[position] = source[position];
        position += 1;
    }
    ret destination;
}

// Insert into a leaf that has room. The key bytes are allocated before the
// slots shift, so a failed allocation leaves the node untouched.
@unsafe
fn insert_leaf(target: &mut BTree, node: *u8, index: i64, key: &str, value: i64) -> bool {
    let stored: *u8 = store_key(target, key);
    if stored == null {
        ret false;
    }
    let words: *i64 = node as *i64;
    let count: i64 = words[1];
    var position: i64 = count;
    while position > index {
        words[KEY_POINTERS + position] = words[KEY_POINTERS + position - 1];
        words[KEY_LENGTHS + position] = words[KEY_LENGTHS + position - 1];
        words[VALUES + position] = words[VALUES + position - 1];
        words[DELETED + position] = words[DELETED + position - 1];
        position -= 1;
    }
    words[KEY_POINTERS + index] = stored as i64;
    words[KEY_LENGTHS + index] = key.byte_len();
    words[VALUES + index] = value;
    words[DELETED + index] = 0;
    words[1] = count + 1;
    ret true;
}

// Split the full child at `parent[index]`, moving its middle key into the
// parent. The parent must have room for one more key.
@unsafe
fn split_child(target: &mut BTree, parent: *u8, index: i64) -> bool {
    let child: *u8 = child_at(parent, index);
    let leaf: bool = is_leaf(child);
    let right: *u8 = new_node(target, leaf);
    if right == null {
        ret false;
    }
    let left_words: *i64 = child as *i64;
    let right_words: *i64 = right as *i64;
    let child_count: i64 = left_words[1];

    var source: i64 = MIDDLE + 1;
    var destination: i64 = 0;
    while source < child_count {
        right_words[KEY_POINTERS + destination] = left_words[KEY_POINTERS + source];
        right_words[KEY_LENGTHS + destination] = left_words[KEY_LENGTHS + source];
        right_words[VALUES + destination] = left_words[VALUES + source];
        right_words[DELETED + destination] = left_words[DELETED + source];
        source += 1;
        destination += 1;
    }
    if leaf == false {
        source = MIDDLE + 1;
        destination = 0;
        while source <= child_count {
            right_words[CHILDREN + destination] = left_words[CHILDREN + source];
            source += 1;
            destination += 1;
        }
    }

    // Save the middle before the parent slots move.
    let middle_pointer: i64 = left_words[KEY_POINTERS + MIDDLE];
    let middle_length: i64 = left_words[KEY_LENGTHS + MIDDLE];
    let middle_value: i64 = left_words[VALUES + MIDDLE];
    let middle_deleted: i64 = left_words[DELETED + MIDDLE];
    let right_count: i64 = child_count - MIDDLE - 1;
    left_words[1] = MIDDLE;
    right_words[1] = right_count;

    let parent_count: i64 = node_count(parent);
    var position: i64 = parent_count;
    while position > index {
        (parent as *i64)[KEY_POINTERS + position] = (parent as *i64)[KEY_POINTERS + position - 1];
        (parent as *i64)[KEY_LENGTHS + position] = (parent as *i64)[KEY_LENGTHS + position - 1];
        (parent as *i64)[VALUES + position] = (parent as *i64)[VALUES + position - 1];
        (parent as *i64)[DELETED + position] = (parent as *i64)[DELETED + position - 1];
        position -= 1;
    }
    position = parent_count;
    while position > index {
        set_child(parent, position + 1, child_at(parent, position));
        position -= 1;
    }
    (parent as *i64)[KEY_POINTERS + index] = middle_pointer;
    (parent as *i64)[KEY_LENGTHS + index] = middle_length;
    (parent as *i64)[VALUES + index] = middle_value;
    (parent as *i64)[DELETED + index] = middle_deleted;
    set_child(parent, index + 1, right);
    (parent as *i64)[1] = parent_count + 1;
    ret true;
}

@unsafe
pub fn set(target: &mut BTree, key: &str, value: i64) -> error? {
    if target.root == null {
        let root: *u8 = new_node(target, true);
        if root == null {
            ret error("btree: out of memory");
        }
        target.root = root;
    }
    if node_count(target.root) == MAX_KEYS {
        let new_root: *u8 = new_node(target, false);
        if new_root == null {
            ret error("btree: out of memory");
        }
        set_child(new_root, 0, target.root);
        if split_child(target, new_root, 0) == false {
            ret error("btree: out of memory");
        }
        target.root = new_root;
    }

    var node: *u8 = target.root;
    while true {
        let (index, found) = lower_bound(node, key);
        if found {
            if key_deleted(node, index) {
                mark_deleted(node, index, false);
                target.count += 1;
            }
            (node as *i64)[VALUES + index] = value;
            ret null;
        }
        if is_leaf(node) {
            if insert_leaf(target, node, index, key, value) == false {
                ret error("btree: out of memory");
            }
            target.count += 1;
            ret null;
        }
        let child: *u8 = child_at(node, index);
        if node_count(child) == MAX_KEYS {
            if split_child(target, node, index) == false {
                ret error("btree: out of memory");
            }
            // The middle key moved into this node: search it again before
            // choosing a child.
            skip;
        }
        node = child;
    }
    ret null;
}

// Value for `key`, or 0 and an error when absent.
@unsafe
pub fn get(target: &BTree, key: &str) -> (i64, error?) {
    var node: *u8 = target.root;
    while node != null {
        let (index, found) = lower_bound(node, key);
        if found {
            if key_deleted(node, index) {
                ret 0, error("btree: missing key");
            }
            ret node_value(node, index), null;
        }
        if is_leaf(node) {
            break;
        }
        node = child_at(node, index);
    }
    ret 0, error("btree: missing key");
}

@unsafe
pub fn get_or(target: &BTree, key: &str, fallback: i64) -> i64 {
    let (value, failure) = get(target, key);
    if failure == null {
        ret value;
    }
    ret fallback;
}

@unsafe
pub fn has(target: &BTree, key: &str) -> bool {
    let (value, failure) = get(target, key);
    ret failure == null;
}

@unsafe
pub fn remove(target: &mut BTree, key: &str) -> error? {
    var node: *u8 = target.root;
    while node != null {
        let (index, found) = lower_bound(node, key);
        if found {
            if key_deleted(node, index) {
                ret error("btree: missing key");
            }
            mark_deleted(node, index, true);
            target.count -= 1;
            ret null;
        }
        if is_leaf(node) {
            break;
        }
        node = child_at(node, index);
    }
    ret error("btree: missing key");
}

// Smallest key in the tree, as a raw slot that may be a tombstone.
@unsafe
fn first_slot(root: *u8) -> (*u8, i64, bool) {
    if root == null {
        ret null, 0, false;
    }
    var node: *u8 = root;
    while is_leaf(node) == false {
        node = child_at(node, 0);
    }
    if node_count(node) == 0 {
        ret null, 0, false;
    }
    ret node, 0, true;
}

// Smallest key strictly greater than `key`, descended from `root`.
//
// A candidate is kept at every level and the search continues into the child
// that sits just after it, so a deeper, smaller key replaces it. The returned
// slot may be a tombstone.
@unsafe
fn successor_slot(root: *u8, key: &str) -> (*u8, i64, bool) {
    var node: *u8 = root;
    var best_node: *u8 = null;
    var best_index: i64 = 0;
    var found: bool = false;
    while node != null {
        let index: i64 = upper_bound(node, key);
        if index < node_count(node) {
            best_node = node;
            best_index = index;
            found = true;
        }
        if is_leaf(node) {
            break;
        }
        node = child_at(node, index);
    }
    ret best_node, best_index, found;
}

// Turn a raw slot into a cursor, skipping tombstones by taking successors.
@unsafe
fn live_cursor(root: *u8, slot: *u8, slot_index: i64, slot_found: bool) -> Cursor {
    var node: *u8 = slot;
    var index: i64 = slot_index;
    var found: bool = slot_found;
    while found {
        if key_deleted(node, index) == false {
            let key: &str = string::from_parts(key_pointer(node, index) as *i8, key_length(node, index));
            ret Cursor {
                key: key,
                value: node_value(node, index),
                valid: true,
            };
        }
        let stored: &str = string::from_parts(key_pointer(node, index) as *i8, key_length(node, index));
        let (next_node, next_index, next_found) = successor_slot(root, stored);
        node = next_node;
        index = next_index;
        found = next_found;
    }
    ret Cursor {
        key: "",
        value: 0,
        valid: false,
    };
}

@unsafe
pub fn first(target: &BTree) -> Cursor {
    let (node, index, found) = first_slot(target.root);
    ret live_cursor(target.root, node, index, found);
}

@unsafe
pub fn advance(target: &BTree, cursor: &mut Cursor) {
    if cursor.valid == false {
        ret;
    }
    let (node, index, found) = successor_slot(target.root, cursor.key);
    (*cursor) = live_cursor(target.root, node, index, found);
}

@unsafe
fn free_chunks(target: &BTree) {
    var chunk: *u8 = target.arena;
    while chunk != null {
        let previous: *u8 = ((chunk as *i64)[0]) as *u8;
        arena::free(chunk);
        chunk = previous;
    }
}

pub fn clear(target: &mut BTree) {
    free_chunks(target);
    (*target) = empty_tree();
}

pub fn free(target: &mut BTree) {
    free_chunks(target);
    (*target) = empty_tree();
}
