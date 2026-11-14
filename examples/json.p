use std::io;
use std::json;
use std::string;

fn main() -> error {
    let document: &str = "{\"name\":\"Ada\",\"age\":36,\"active\":true}";
    if !json::valid(document) {
        ret error("invalid JSON document");
    }

    let name: String = json::string_value(document, "name");

    var age: i64;
    var age_error: error;
    age, age_error = json::i64_value(document, "age");
    if age_error != null {
        ret age_error;
    }

    var active: bool;
    var active_error: error;
    active, active_error = json::bool_value(document, "active");
    if active_error != null {
        ret active_error;
    }

    io::println(string::format(
        "name={} age={} active={}",
        name.as_str(),
        age,
        active
    ));
    io::println(string::format(
        "has name={} has missing={}",
        json::has_key(document, "name"),
        json::has_key(document, "missing")
    ));

    let quoted: String = json::quote("line\n\"quoted\"");
    io::println(string::format("quoted={}", quoted.as_str()));

    let nested: &str = "{\"user\":{\"name\":\"Grace\",\"roles\":[\"admin\",\"dev\"]}}";
    let nested_name: String = json::string_at(nested, "user.name");
    let second_role: String = json::string_at(nested, "user.roles.1");
    io::println(string::format(
        "nested name={} role={}",
        nested_name.as_str(),
        second_role.as_str()
    ));
}
