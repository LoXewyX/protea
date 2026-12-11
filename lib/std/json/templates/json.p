pub class {{type}} {
    pub fn to_json(self: &{{type}}) -> String {
        var output: String = std::string::new(64);
        output.push(123 as i8);
{{#fields}}{{#comma}}
        output.push(44 as i8);{{/comma}}
        std::json::push_key(&mut output, "{{name}}");
{{#is_string}}        std::json::push_string(&mut output, self.{{name}}.as_str());
{{/is_string}}{{#is_bool}}        std::json::push_bool(&mut output, self.{{name}});
{{/is_bool}}{{#is_number}}        std::json::{{writer}}(&mut output, {{write_expr}});
{{/is_number}}{{#is_nested}}        let nested_{{index}}: String = self.{{name}}.to_json();
        std::json::push_raw(&mut output, nested_{{index}}.as_str());
{{/is_nested}}{{/fields}}
        output.push(125 as i8);
        ret output;
    }

    pub fn from_json(self: &mut {{type}}, text: &str) -> error? {
        if !std::json::valid(text) {
            ret error("json: invalid document");
        }
        var field_error: error?;
{{#fields}}{{#is_string}}
        field_error = std::json::read_string(&mut (*self).{{name}}, text, "{{name}}");
        if field_error != null { ret field_error; }
{{/is_string}}{{#is_bool}}
        var flag_{{index}}: bool;
        flag_{{index}}, field_error = std::json::bool_at(text, "{{name}}");
        if field_error != null { ret field_error; }
        self.{{name}} = flag_{{index}};
{{/is_bool}}{{#is_number}}
        var number_{{index}}: {{number_type}};
        number_{{index}}, field_error = std::json::{{reader}}(text, "{{name}}");
        if field_error != null { ret field_error; }
        self.{{name}} = number_{{index}} {{read_cast}};
{{/is_number}}{{#is_nested}}
        let nested_{{index}}: String = std::json::raw_at(text, "{{name}}");
        field_error = self.{{name}}.from_json(nested_{{index}}.as_str());
        if field_error != null { ret field_error; }
{{/is_nested}}{{/fields}}
        ret null;
    }
}
