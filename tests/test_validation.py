from app.validation import MAX_PROBLEM_LENGTH, MAX_PROBLEMS, find_schema_problems


def test_valid_input_has_no_problems():
    schema = {"type": "object", "properties": {"message": {"type": "string"}}, "required": ["message"]}

    assert find_schema_problems(schema, {"message": "hello"}) == []


def test_nested_field_is_named_by_its_path():
    schema = {
        "type": "object",
        "properties": {"customer": {"type": "object", "properties": {"email": {"type": "string"}}}},
    }

    problems = find_schema_problems(schema, {"customer": {"email": 5}})

    assert problems == [{"path": "customer.email", "problem": "5 is not of type 'string'"}]


def test_list_item_is_named_by_its_position():
    schema = {"type": "object", "properties": {"tags": {"type": "array", "items": {"type": "string"}}}}

    problems = find_schema_problems(schema, {"tags": ["ok", 7]})

    assert [problem["path"] for problem in problems] == ["tags.1"]


def test_every_missing_field_is_named_once():
    schema = {"type": "object", "required": ["first", "second"]}

    problems = find_schema_problems(schema, {})

    assert problems == [
        {"path": "first", "problem": "is required"},
        {"path": "second", "problem": "is required"},
    ]


def test_problem_at_the_top_level_is_marked_as_the_input():
    problems = find_schema_problems({"type": "object"}, "just text")

    assert [problem["path"] for problem in problems] == ["(input)"]


def test_long_values_are_not_echoed_back_in_full():
    problems = find_schema_problems({"type": "integer"}, "x" * 5000)

    assert len(problems[0]["problem"]) <= MAX_PROBLEM_LENGTH


def test_number_of_reported_problems_is_capped():
    schema = {"type": "array", "items": {"type": "string"}}

    problems = find_schema_problems(schema, list(range(500)))

    assert len(problems) == MAX_PROBLEMS
