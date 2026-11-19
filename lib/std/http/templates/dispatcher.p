@unused
fn {{dispatcher}}(method: String, path: String, query: String, body: String) -> String {
    let {{method_variable}}: &str = method.as_str();
    let {{path_variable}}: &str = path.as_str();
{{#groups}}
    if {{method_variable}} == {{literal}} {
{{#cases}}
        if {{condition}} {
{{#bindings}}
            {{line}}
{{/bindings}}
            ret {{call}};
        }
{{/cases}}
    }
{{/groups}}
    ret {{fallback}};
}
