from lineups_agent.names import normalize_name


def test_accents():
    assert normalize_name("Nikola Jokić") == "nikola jokic"


def test_punctuation_and_whitespace():
    assert normalize_name("  De'Aaron  Fox ") == "deaaron fox"


def test_suffix_dot():
    assert normalize_name("Jaren Jackson Jr.") == "jaren jackson jr"


def test_hyphen_becomes_space():
    assert normalize_name("Karl-Anthony Towns") == "karl anthony towns"
