// Benchmark std::json validation and typed accessors.
//
// Build and run:
//   ./proteac.py benchmarks/json/benchmark.p -O2 -o /tmp/json_bench
//   taskset -c 0 /tmp/json_bench
//
// Each round validates the document once, reads four top-level fields and two
// dotted paths. The checksum guards against dead-code removal.
use std::io;
use std::json;
use std::string;
use std::time;

fn main() -> error? {
    let document: &str = "{\"name\":\"Ada Lovelace\",\"note\":\"a\\nb\\t\\\"c\\\\d\\/e\\u00e9\",\"emoji\":\"\\ud83d\\ude00\",\"age\":36,\"negative\":-7,\"score\":1.5e2,\"active\":true,\"tags\":[\"a\",2,{\"x\":null}],\"user\":{\"name\":\"Grace\",\"roles\":[\"admin\",\"dev\"],\"address\":{\"city\":\"Paris\",\"zip\":\"75001\"}},\"stats\":{\"values\":[10,20,30]}}";
    let rounds: i64 = 20000;

    var started: i64;
    var started_error: error?;
    started, started_error = time::now_ns();
    if started_error != null {
        ret started_error;
    }

    var checksum: i64 = 0;
    var index: i64 = 0;
    while index < rounds {
        if json::valid(document) {
            checksum += 1;
        }
        index += 1;
    }

    index = 0;
    while index < rounds {
        let name: String = json::string_value(document, "name");
        checksum += name.byte_len();

        var age: i64;
        var age_error: error?;
        age, age_error = json::i64_value(document, "age");
        if age_error != null {
            ret age_error;
        }
        checksum += age;

        var score: f64;
        var score_error: error?;
        score, score_error = json::f64_value(document, "score");
        if score_error != null {
            ret score_error;
        }
        checksum += (score as i64);

        var active: bool;
        var active_error: error?;
        active, active_error = json::bool_value(document, "active");
        if active_error != null {
            ret active_error;
        }
        if active {
            checksum += 1;
        }

        let role: String = json::string_at(document, "user.roles.1");
        checksum += role.byte_len();

        var second: i64;
        var second_error: error?;
        second, second_error = json::i64_at(document, "stats.values.1");
        if second_error != null {
            ret second_error;
        }
        checksum += second;
        index += 1;
    }

    var finished: i64;
    var finished_error: error?;
    finished, finished_error = time::now_ns();
    if finished_error != null {
        ret finished_error;
    }

    let reparsing_ms: i64 = (finished - started) / 1000000;

    // Same six reads against an index built once. The document is parsed
    // outside the loop, so the timed part is only the path resolution and the
    // decode of the value asked for.
    var doc: Parsed = json::parse(document);
    if !json::valid_handle(&doc) {
        ret error("json: the document did not index");
    }

    started, started_error = time::now_ns();
    if started_error != null {
        ret started_error;
    }

    index = 0;
    while index < rounds {
        let name2: String = json::str_in(&doc, "name");
        checksum += name2.byte_len();

        var age2: i64;
        var age_err2: error?;
        age2, age_err2 = json::i64_in(&doc, "age");
        if age_err2 != null {
            ret age_err2;
        }
        checksum += age2;

        var score2: f64;
        var score_err2: error?;
        score2, score_err2 = json::f64_in(&doc, "score");
        if score_err2 != null {
            ret score_err2;
        }
        checksum += (score2 as i64);

        var active2: bool;
        var active_err2: error?;
        active2, active_err2 = json::bool_in(&doc, "active");
        if active_err2 != null {
            ret active_err2;
        }
        if active2 {
            checksum += 1;
        }

        let role2: String = json::str_in(&doc, "user.roles.1");
        checksum += role2.byte_len();

        var second2: i64;
        var second_err2: error?;
        second2, second_err2 = json::i64_in(&doc, "stats.values.1");
        if second_err2 != null {
            ret second_err2;
        }
        checksum += second2;
        index += 1;
    }

    finished, finished_error = time::now_ns();
    if finished_error != null {
        ret finished_error;
    }
    let indexed_ms: i64 = (finished - started) / 1000000;

    // Cost of the index itself, one document at a time.
    started, started_error = time::now_ns();
    if started_error != null {
        ret started_error;
    }
    let parse_rounds: i64 = 2000;
    index = 0;
    while index < parse_rounds {
        var fresh: Parsed = json::parse(document);
        checksum += json::node_count(&fresh);
        json::release(&mut fresh);
        index += 1;
    }
    finished, finished_error = time::now_ns();
    if finished_error != null {
        ret finished_error;
    }
    let parse_ns: i64 = (finished - started) / parse_rounds;

    json::release(&mut doc);
    io::println(checksum);
    io::println(reparsing_ms);
    io::println(indexed_ms);
    io::println(parse_ns);
    ret null;
}
