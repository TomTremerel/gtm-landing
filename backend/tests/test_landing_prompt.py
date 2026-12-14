from prompts.landing import (
    ALL_SLOTS,
    ALL_SLOTS_ORDERED,
    build_landing_prompt_messages,
    placeholder,
    validate_landing_html,
)


def _valid_html() -> str:
    body = "".join(f"<p>{placeholder(slot)}</p>" for slot in ALL_SLOTS_ORDERED)
    return (
        f'<html><body><a href="{placeholder("cta_url")}">{placeholder("cta_label")}</a>'
        f"{body}</body></html>"
    )


def test_slot_names_are_unique_and_counted() -> None:
    assert len(ALL_SLOTS_ORDERED) == len(ALL_SLOTS) == 8 + 12 + 9 + 15 + 20


def test_valid_html_passes() -> None:
    assert validate_landing_html(_valid_html()) == []


def test_missing_and_unknown_placeholders_are_reported() -> None:
    html = _valid_html().replace(placeholder("icp_logic"), placeholder("icp_lgic"))
    errors = validate_landing_html(html)
    assert any("missing placeholders: icp_logic" in e for e in errors)
    assert any("unknown placeholders: icp_lgic" in e for e in errors)


def test_malformed_placeholder_is_reported() -> None:
    errors = validate_landing_html(_valid_html() + "<p>{{ICP Summary}}</p>")
    assert any("malformed placeholder" in e for e in errors)


def test_placeholder_in_forbidden_attribute_is_reported() -> None:
    html = _valid_html() + f'<div class="{placeholder("icp_logic")}"></div>'
    assert any("class" in e for e in validate_landing_html(html))


def test_placeholder_in_href_is_allowed() -> None:
    html = _valid_html() + f'<a href="{placeholder("lookalike_1_domain")}">x</a>'
    assert validate_landing_html(html) == []


def test_img_tag_is_rejected() -> None:
    assert any("<img>" in e for e in validate_landing_html(_valid_html() + '<img src="a.png">'))


def test_logo_img_is_allowed_only_with_logo_url() -> None:
    logo = f'<img src="{placeholder("logo_url")}" alt="" data-if="logo_url">'
    assert validate_landing_html(_valid_html() + logo) == []
    other = f'<img src="{placeholder("icp_logic")}" alt="">'
    errors = validate_landing_html(_valid_html() + other)
    assert any("<img>" in e for e in errors) and any("src" in e for e in errors)


def test_unknown_data_if_is_reported() -> None:
    html = _valid_html() + '<div data-if="nope"></div>'
    assert any("data-if" in e for e in validate_landing_html(html))


def test_prompt_lists_every_slot_and_sends_images() -> None:
    messages = build_landing_prompt_messages(["data:image/png;base64,AAAA"])
    assert messages[0]["role"] == "system"
    content = messages[1]["content"]
    assert isinstance(content, list)
    assert content[0]["type"] == "image_url"
    text = content[-1]["text"]  # type: ignore[typeddict-item]
    for slot in ALL_SLOTS_ORDERED:
        assert placeholder(slot) in text
    assert "Use the exact text from the screenshot" not in text


def test_french_prompt_lists_every_fixed_text_translation() -> None:
    from prompts.landing import FIXED_TEXTS, build_landing_prompt_messages

    assert set(FIXED_TEXTS) == set(__import__("prompts.landing", fromlist=["x"]).FIXED_TEXTS_FR)
    text = build_landing_prompt_messages([], "fr")[1]["content"][-1]["text"]
    assert 'lang="fr"' in text and "Qui achète" in text
    assert "Language: French" not in build_landing_prompt_messages([], "en")[1]["content"][-1]["text"]


def test_photo_images_are_allowed_only_with_their_slots() -> None:
    ok = _valid_html().replace("</body>", '<img src="{{image_1_url}}" alt=""></body>')
    assert validate_landing_html(ok) == []
    bad = ok.replace("{{image_1_url}}", "https://x.co/a.jpg")
    assert any("<img>" in e for e in validate_landing_html(bad))


def test_design_tokens_are_added_to_the_prompt_only_when_given() -> None:
    with_tokens = build_landing_prompt_messages([], "en", "- Fonts, most used first: Inter")[1]["content"][-1]["text"]
    assert "Measured from the company's own stylesheets" in with_tokens and "Fonts, most used first: Inter" in with_tokens
    assert "Measured from" not in build_landing_prompt_messages([], "en")[1]["content"][-1]["text"]
    assert "Fidelity (most important)" in with_tokens


def test_page_outline_replaces_the_screenshot_when_no_image() -> None:
    text = build_landing_prompt_messages([], "en", page_outline="h1 100x50 y0 {font Inter}")[1]["content"][-1]["text"]
    assert "No screenshot is provided." in text and "h1 100x50 y0 {font Inter}" in text
    with_image = build_landing_prompt_messages(["data:image/jpeg;base64,AA"], "en", page_outline="x")[1]["content"][-1]["text"]
    assert "No screenshot is provided." not in with_image


def test_contact_panel_is_part_of_the_brief_and_contact_photos_are_allowed_images() -> None:
    text = build_landing_prompt_messages([], "fr")[1]["content"][-1]["text"]
    assert "Who to contact" in text and "Qui contacter" in text and "Never show an email address or a phone number" in text
    assert "lookalike_1_contact_photo" in text and "exactly four kinds of href" in text
    ok = _valid_html().replace("</body>", '<img src="{{lookalike_3_contact_photo}}" alt=""></body>')
    assert validate_landing_html(ok) == []
    assert any("<img>" in e for e in validate_landing_html(ok.replace("{{lookalike_3_contact_photo}}", "{{lookalike_9_contact_photo}}")))
