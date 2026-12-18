// Fast, non-cryptographic hashing helpers.
//
// Import with `use std::hash;`. These functions are intentionally fast and
// insecure: they are suitable for hash tables and checksums, but not for
// security-sensitive uses.

use std::string;

// Standard 64-bit FNV-1a. This keeps the conventional byte-by-byte result and
// matches the value produced by `protea.accel.fnv1a_64`.
@inline
@unsafe
pub fn fnv1a_64(text: &str) -> u64 {
    let {source: *u8 = text.as_ptr() as *u8, length: i64 = text.byte_len()};
    var {hash: u64 = 14695981039346656037, index: i64 = 0};
    while index < length {
        hash ^= (source[index] as u64);
        hash *= 1099511628211;
        index += 1;
    }
    hash
}

// A faster FNV-variant that mixes eight bytes per multiplication. It is not
// the standard FNV-1a result, but it is deterministic, fast, and insecure.
@inline
@unsafe
pub fn fast(text: &str) -> u64 {
    let {source: *u8 = text.as_ptr() as *u8, length: i64 = text.byte_len()};
    var {hash: u64 = 14695981039346656037, position: i64 = 0};
    while position + 8 <= length {
        let {word_ptr: *u8 = &raw source[position], word: u64 = (word_ptr as *u64)[0]};
        hash ^= word;
        hash *= 1099511628211;
        position += 8;
    }
    while position < length {
        hash ^= (source[position] as u64);
        hash *= 1099511628211;
        position += 1;
    }
    hash
}

// Common short spellings.
@inline
@unsafe
pub fn fnv1a(text: &str) -> u64 {
    fnv1a_64(text)
}

@inline
@unsafe
pub fn fnv_1a_64(text: &str) -> u64 {
    fnv1a_64(text)
}

@inline
@unsafe
pub fn hash(text: &str) -> u64 {
    fast(text)
}

@inline
@unsafe
pub fn insecure(text: &str) -> u64 {
    fast(text)
}

// Compare two strings in constant time. Returns false when their lengths or
// bytes differ, without returning early on the first mismatch.
@inline
@unsafe
pub fn constant_time_eq(left: &str, right: &str) -> bool {
    let {
        left_source: *u8 = left.as_ptr() as *u8,
        right_source: *u8 = right.as_ptr() as *u8,
        left_length: i64 = left.byte_len(),
        right_length: i64 = right.byte_len()
    };
    var {difference: u64 = (left_length ^ right_length) as u64, length: i64 = left_length};
    if right_length > length {
        length = right_length
    }
    var index: i64 = 0;
    while index < length {
        var {left_byte: u64 = 0, right_byte: u64 = 0};
        if index < left_length {
            left_byte = left_source[index] as u64
        }
        if index < right_length {
            right_byte = right_source[index] as u64
        }
        difference |= left_byte ^ right_byte;
        index += 1;
    }
    difference == 0
}

use std::array;

@unsafe
inline fn sha256_hex_digit(value: u32) -> i8 {
    if value < 10 {
        ret (48 + value) as i8
    }
    (97 + (value - 10)) as i8
}

@unsafe
inline fn sha256_rotr(value: u32, count: i64) -> u32 {
    (value >> (count as u32)) | (value << ((32 - count) as u32))
}

// SHA-256 of the input bytes, returned as a lowercase hexadecimal string.
@unsafe
pub fn sha256(text: &str) -> String {
    let {source: *u8 = text.as_ptr() as *u8, length: i64 = text.byte_len()};

    let bit_length: u64 = (length as u64) * 8;
    var padded_length: i64 = length + 9;
    while padded_length % 64 != 0 {
        padded_length += 1;
    }

    var data: u8[] = array::new<u8>(padded_length);
    let data_ptr: *u8 = data.as_ptr();
    var zero_index: i64 = 0;
    while zero_index < padded_length {
        data_ptr[zero_index] = 0;
        zero_index += 1;
    }
    var copy_index: i64 = 0;
    while copy_index < length {
        data_ptr[copy_index] = source[copy_index];
        copy_index += 1;
    }
    data_ptr[length] = 128;
    var {shift: i64 = 56, length_index: i64 = 0};
    while length_index < 8 {
        data_ptr[padded_length - 8 + length_index] = ((bit_length >> (shift as u64)) & 255) as u8;
        shift -= 8;
        length_index += 1;
    }

    var {
        h0: u32 = 0x6a09e667,
        h1: u32 = 0xbb67ae85,
        h2: u32 = 0x3c6ef372,
        h3: u32 = 0xa54ff53a,
        h4: u32 = 0x510e527f,
        h5: u32 = 0x9b05688c,
        h6: u32 = 0x1f83d9ab,
        h7: u32 = 0x5be0cd19
    };

    var k: u32[64];
    k[0] = 0x428a2f98;
    k[1] = 0x71374491;
    k[2] = 0xb5c0fbcf;
    k[3] = 0xe9b5dba5;
    k[4] = 0x3956c25b;
    k[5] = 0x59f111f1;
    k[6] = 0x923f82a4;
    k[7] = 0xab1c5ed5;
    k[8] = 0xd807aa98;
    k[9] = 0x12835b01;
    k[10] = 0x243185be;
    k[11] = 0x550c7dc3;
    k[12] = 0x72be5d74;
    k[13] = 0x80deb1fe;
    k[14] = 0x9bdc06a7;
    k[15] = 0xc19bf174;
    k[16] = 0xe49b69c1;
    k[17] = 0xefbe4786;
    k[18] = 0x0fc19dc6;
    k[19] = 0x240ca1cc;
    k[20] = 0x2de92c6f;
    k[21] = 0x4a7484aa;
    k[22] = 0x5cb0a9dc;
    k[23] = 0x76f988da;
    k[24] = 0x983e5152;
    k[25] = 0xa831c66d;
    k[26] = 0xb00327c8;
    k[27] = 0xbf597fc7;
    k[28] = 0xc6e00bf3;
    k[29] = 0xd5a79147;
    k[30] = 0x06ca6351;
    k[31] = 0x14292967;
    k[32] = 0x27b70a85;
    k[33] = 0x2e1b2138;
    k[34] = 0x4d2c6dfc;
    k[35] = 0x53380d13;
    k[36] = 0x650a7354;
    k[37] = 0x766a0abb;
    k[38] = 0x81c2c92e;
    k[39] = 0x92722c85;
    k[40] = 0xa2bfe8a1;
    k[41] = 0xa81a664b;
    k[42] = 0xc24b8b70;
    k[43] = 0xc76c51a3;
    k[44] = 0xd192e819;
    k[45] = 0xd6990624;
    k[46] = 0xf40e3585;
    k[47] = 0x106aa070;
    k[48] = 0x19a4c116;
    k[49] = 0x1e376c08;
    k[50] = 0x2748774c;
    k[51] = 0x34b0bcb5;
    k[52] = 0x391c0cb3;
    k[53] = 0x4ed8aa4a;
    k[54] = 0x5b9cca4f;
    k[55] = 0x682e6ff3;
    k[56] = 0x748f82ee;
    k[57] = 0x78a5636f;
    k[58] = 0x84c87814;
    k[59] = 0x8cc70208;
    k[60] = 0x90befffa;
    k[61] = 0xa4506ceb;
    k[62] = 0xbef9a3f7;
    k[63] = 0xc67178f2;

    var block_offset: i64 = 0;
    while block_offset < padded_length {
        var w: u32[64];
        var word_index: i64 = 0;
        while word_index < 16 {
            let byte_index: i64 = block_offset + word_index * 4;
            w[word_index] = ((data_ptr[byte_index] as u32) << 24) | ((data_ptr[byte_index + 1] as u32) << 16) | ((data_ptr[byte_index + 2] as u32) << 8) | (data_ptr[byte_index + 3] as u32);
            word_index += 1;
        }
        while word_index < 64 {
            let s0: u32 = sha256_rotr(w[word_index - 15],
                7) ^ sha256_rotr(w[word_index - 15],
                18) ^ w[word_index - 15] >> 3;
            let s1: u32 = sha256_rotr(w[word_index - 2],
                17) ^ sha256_rotr(w[word_index - 2],
                19) ^ w[word_index - 2] >> 10;
            w[word_index] = w[word_index - 16] + s0 + w[word_index - 7] + s1;
            word_index += 1;
        }

        var {
            a: u32 = h0,
            b: u32 = h1,
            c: u32 = h2,
            d: u32 = h3,
            e: u32 = h4,
            f: u32 = h5,
            g: u32 = h6,
            h: u32 = h7
        };

        var round: i64 = 0;
        while round < 64 {
            let {
                big_s1: u32 = sha256_rotr(e, 6) ^ sha256_rotr(e, 11) ^ sha256_rotr(e, 25),
                ch: u32 = e & f ^ (e ^ 0xffffffff) & g,
                temp1: u32 = h + big_s1 + ch + k[round] + w[round],
                big_s0: u32 = sha256_rotr(a, 2) ^ sha256_rotr(a, 13) ^ sha256_rotr(a, 22),
                maj: u32 = a & b ^ a & c ^ b & c,
                temp2: u32 = big_s0 + maj
            };

            h = g;
            g = f;
            f = e;
            e = d + temp1;
            d = c;
            c = b;
            b = a;
            a = temp1 + temp2;
            round += 1;
        }

        h0 += a;
        h1 += b;
        h2 += c;
        h3 += d;
        h4 += e;
        h5 += f;
        h6 += g;
        h7 += h;

        block_offset += 64;
    }

    data.free();

    var {
        result: String = string::new(64),
        words: u32[8] = [h0, h1, h2, h3, h4, h5, h6, h7],
        word_pos: i64 = 0
    };
    while word_pos < 8 {
        var shift_amount: i64 = 28;
        while shift_amount >= 0 {
            let nibble: u32 = (words[word_pos] >> (shift_amount as u32)) & 15;
            result.push(sha256_hex_digit(nibble));
            shift_amount -= 4;
        }
        word_pos += 1;
    }
    result
}
