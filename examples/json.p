use std::io;
use std::json;
use std::string;

// `@derive(Json)` generates `to_json` and `from_json` for a named-field type:
// the JSON object keys are the field names, and fields are written and read
// with their own JSON type. A field whose type is another derived type becomes
// a nested object.
@derive(Json)
type Address { street: String, number: u32 }

@derive(Json)
type Person { name: String, age: i64, score: f64, active: bool, address: Address }

fn main() -> error? {
    let document: &str = r#"{"name":"Ada","age":36,"active":true}"#;
    if !json::valid(document) {
        ret error("invalid JSON document");
    }

    let name: String = json::string_value(document, "name");

    var age: i64;
    var age_error: error?;
    age, age_error = json::i64_value(document, "age");
    if age_error != null {
        ret age_error;
    }

    var active: bool;
    var active_error: error?;
    active, active_error = json::bool_value(document, "active");
    if active_error != null {
        ret active_error;
    }

    io::println("name={} age={} active={}".fmt(
        name.as_str(),
        age,
        active
    ));
    io::println("has name={} has missing={}".fmt(
        json::has_key(document, "name"),
        json::has_key(document, "missing")
    ));

    let quoted: String = json::quote("line\n\"quoted\"");
    io::println("quoted={}".fmt(quoted.as_str()));

    let nested: &str = r#"{"user":{"name":"Grace","roles":["admin","dev"]}}"#;
    let nested_name: String = json::string_at(nested, "user.name");
    let second_role: String = json::string_at(nested, "user.roles.1");
    io::println("nested name={} role={}".fmt(
        nested_name.as_str(),
        second_role.as_str()
    ));

    // A named-field type exports itself with `to_json`. The result is a plain
    // document that `json::get` can read and that `from_json` can load back.
    var person: Person = Person {
        name: string::from_str("Ada"),
        age: age,
        score: 1.5,
        active: active,
        address: Address { street: string::from_str("St. James's Square"), number: 12 }
    };
    let exported: String = person.to_json();
    io::println(exported.as_str());
    let exported_age: String = json::get(exported.as_str(), "age");
    io::println("exported age={}".fmt(exported_age.as_str()));

    // `from_json` rewrites the fields of an existing value and reports whether
    // the document matched the type. Fields and nested objects are required.
    let parse_error: error? = person.from_json(exported.as_str());
    if parse_error != null {
        ret parse_error;
    }
    io::println("loaded={} from={}".fmt(
        person.name.as_str(),
        person.address.street.as_str()
    ));
    io::println(person.address.number);

    // Mutation never rewrites the input: `set` and `rm` return a new document.
    let updated: String = json::set(document, "age", "37");
    let removed: String = json::rm(updated.as_str(), "active");
    io::println(updated.as_str());
    io::println(removed.as_str());
    ret null;
}
