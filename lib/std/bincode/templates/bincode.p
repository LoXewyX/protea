pub class {{type}} {
    pub fn to_bytes(self: &{{type}}) -> u8[] {
        var output: u8[] = std::bincode::new_bytes();
        self.write_to(&mut output);
        ret output;
    }

    pub fn write_to(self: &{{type}}, output: &mut u8[]) {
{{#fields}}{{#is_string}}        std::bincode::write_string(output, self.{{name}}.as_str());
{{/is_string}}{{#is_bool}}        std::bincode::write_bool(output, self.{{name}});
{{/is_bool}}{{#is_number}}        std::bincode::{{writer}}(output, self.{{name}});
{{/is_number}}{{#is_nested}}        self.{{name}}.write_to(output);
{{/is_nested}}{{/fields}}    }

    pub fn from_bytes(self: &mut {{type}}, data: &u8[]) -> error? {
        var reader: Reader = std::bincode::new_reader(data);
        let read_error: error? = self.read_from(&mut reader);
        if read_error != null {
            ret read_error;
        }
        std::bincode::ensure_consumed(&reader);
    }

    pub fn read_from(self: &mut {{type}}, reader: &mut Reader) -> error? {
{{#fields}}{{#is_nested}}        var nested_error_{{index}}: error? = self.{{name}}.read_from(reader);
        if nested_error_{{index}} != null {
            ret nested_error_{{index}};
        }
{{/is_nested}}{{#is_string}}        var error_{{index}}: error? = null;
        error_{{index}} = std::bincode::read_string(reader, &mut self.{{name}});
        if error_{{index}} != null {
            ret error_{{index}};
        }
{{/is_string}}{{#is_bool}}        var value_{{index}}: bool;
        var error_{{index}}: error? = null;
        value_{{index}}, error_{{index}} = std::bincode::read_bool(reader);
        if error_{{index}} != null {
            ret error_{{index}};
        }
        self.{{name}} = value_{{index}};
{{/is_bool}}{{#is_number}}        var value_{{index}}: {{type}};
        var error_{{index}}: error? = null;
        value_{{index}}, error_{{index}} = std::bincode::{{reader}}(reader);
        if error_{{index}} != null {
            ret error_{{index}};
        }
        self.{{name}} = value_{{index}};
{{/is_number}}{{/fields}}        ret null;
    }
}
