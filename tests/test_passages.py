from lucidfetch.passages import select_passage


def test_table_selection_keeps_headers_and_the_matching_row():
    table = "\n".join(
        [
            "| Line item | 2023 | 2022 |",
            "| --- | ---: | ---: |",
            "| Cash and cash equivalents | 25 | 20 |",
            "| Total current assets | 140 | 110 |",
            "| Goodwill | 80 | 70 |",
        ]
    )

    selected = select_passage(
        "total current assets in 2023",
        "Consolidated Balance Sheet",
        "table",
        table,
    )

    assert "| Line item | 2023 | 2022 |" in selected
    assert "| Total current assets | 140 | 110 |" in selected
    assert "Cash and cash equivalents" not in selected
    assert "Goodwill" not in selected


def test_sentence_selection_preserves_negation_and_qualifiers_verbatim():
    text = (
        "General policy overview. "
        "The policy does not apply to accounts created before 2020, "
        "even when they remain active. "
        "This exception ends on 30 June 2027."
    )

    selected = select_passage(
        "does the policy apply to accounts created before 2020",
        "Policy",
        "section",
        text,
    )

    assert "does not apply" in selected
    assert "even when they remain active" in selected


def test_sentence_selection_prefers_highest_scoring_sentence_later_in_text():
    text = (
        "Alpha note one. "
        "Alpha note two. "
        "Alpha note three. "
        "Alpha note four. "
        "Alpha beta gamma exact target sentence."
    )

    selected = select_passage(
        "alpha beta gamma exact target",
        "Notes",
        "section",
        text,
    )

    assert "exact target sentence" in selected
