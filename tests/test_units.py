import json

import pytest

from ankiscribe import anki, config, fieldroles, media, prompts
from ankiscribe.textutil import extract_json, furigana_to_kana, furigana_to_plain, strip_html, tts_text

MINING = ['Expression', 'ExpressionFurigana', 'ExpressionReading', 'ExpressionAudio', 'MainDefinition', 'Sentence',
          'SentenceFurigana', 'SentenceAudio', 'Hint', 'FullDefinition', 'Image', 'Translation', 'PitchPosition',
          'Frequency', 'FreqSort', 'MiscInfo', 'ExtraField', '*IsSentenceCard']

SAMPLE = {
    "Expression": "平定", "ExpressionFurigana": "平定[へいてい]", "ExpressionReading": "へいてい",
    "ExpressionAudio": "[sound:a.mp3]", "Sentence": "尾張の<b>平定</b>が", "SentenceAudio": "[sound:b.aac]",
    "FullDefinition": '<div class="yomitan-glossary">x<img src="dict.png"></div>', "Image": '<img src="c.jpg">',
    "PitchPosition": '<span class="memento-pitch-position">[0]</span>', "*IsSentenceCard": "x",
}

SAMPLE2 = {**SAMPLE, "Expression": "和睦", "ExpressionFurigana": "和睦[わぼく]", "ExpressionReading": "わぼく"}


def test_extract_json_variants():
    assert extract_json('{"a": 1}') == {"a": 1}
    assert extract_json('Sure!\n```json\n{"a": [1, 2]}\n```') == {"a": [1, 2]}
    assert extract_json('Here: {"a": "}{"} trailing') == {"a": "}{"}
    assert extract_json('{"a": [1, 2,],}') == {"a": [1, 2]}
    with pytest.raises(ValueError):
        extract_json("no json here")


def test_furigana_and_html():
    s = "本日[ほんじつ]は 尾張[おわり]の<b> 平定[へいてい]</b>が"
    assert furigana_to_kana(strip_html(s)) == "ほんじつはおわりのへいていが"
    assert furigana_to_plain("懸[か]け 橋[はし]") == "懸け橋"
    assert tts_text("[sound:x.mp3]<b>お金[かね]</b>") == "おかね"
    assert strip_html("a<br>b&amp;c") == "a\nb&c"


def test_guess_roles_for_mining_note():
    cfg = fieldroles.guess(MINING, [SAMPLE, SAMPLE2])
    roles = {k: v["role"] for k, v in cfg["fields"].items()}
    assert roles["Expression"] == "text"
    assert roles["ExpressionAudio"] == "word_audio"
    assert roles["SentenceAudio"] == "sentence_audio"
    assert roles["Image"] == "image"
    assert roles["PitchPosition"] == "pitch"
    assert roles["FullDefinition"] == "skip"
    assert roles["Frequency"] == roles["FreqSort"] == "skip"
    assert roles["*IsSentenceCard"] == "fixed" and cfg["fields"]["*IsSentenceCard"]["value"] == "x"
    assert roles["MainDefinition"] == roles["Translation"] == "text"
    assert cfg["term_field"] == "Expression"
    assert cfg["reading_field"] == "ExpressionReading"
    assert cfg["sentence_field"] == "Sentence"


def test_merged_keeps_saved_and_adds_new_fields():
    saved = {"fields": {"Expression": {"role": "text", "prompt": "kanji", "value": ""}}, "instructions": "be short",
             "term_field": "Gone"}
    cfg = fieldroles.merged(["Expression", "Image"], [], saved)
    assert cfg["fields"]["Expression"]["prompt"] == "kanji"
    assert cfg["fields"]["Image"]["role"] == "image"
    assert cfg["instructions"] == "be short"
    assert cfg["term_field"] == "Expression"


def test_pitch_value_copies_markup():
    assert fieldroles.pitch_value(2, [SAMPLE], "PitchPosition") == '<span class="memento-pitch-position">[2]</span>'
    assert fieldroles.pitch_value(1, [], "PitchPosition") == "[1]"


def test_settings_mask_and_keep(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "SETTINGS_FILE", tmp_path / "settings.json")
    config.update({"providers": {"gemini_api": {"api_key": "secret"}}})
    pub = config.public(config.load())
    assert pub["providers"]["gemini_api"]["api_key"] == config.MASK
    config.update({"providers": {"gemini_api": {"api_key": config.MASK, "model": "m"}}})
    assert config.load()["providers"]["gemini_api"]["api_key"] == "secret"
    assert (tmp_path / "settings.json").stat().st_mode & 0o777 == 0o600


def test_fill_prompt_lists_only_text_fields():
    cfg = fieldroles.guess(MINING, [SAMPLE, SAMPLE2])
    p = prompts.fill_prompt(cfg, "Mining-JP", [{"term": "樹氷", "hint": ""}], [SAMPLE], "", "auto", True)
    assert '- "MainDefinition"' in p and '- "ExpressionAudio"' not in p and '- "Frequency"' not in p
    assert '"term": "樹氷"' in p


def test_pitch_comes_from_the_source_names():
    assert media._pitch_from([{"name": "JPod"}, {"name": "NHK16 ハ＼シ [2]", "url": "x"}]) == 2
    url = "http://localhost:5050/files/nhk_%E3%83%98_0_%E3%81%B8_%E5%B9%B3.mp3"  # an old NHK file name
    assert media._pitch_from([{"name": "nhk", "url": url}]) == 0
    assert media._pitch_from([{"name": "Forvo (someone_1)", "url": "a/1.mp3"}]) is None


def test_replies_with_preambles_and_line_breaks_in_strings():
    reply = 'As noted in [1], here you go: {"note": "x"} {"items": [{"term": "a\nb"}]}'
    assert extract_json(reply, "items") == {"items": [{"term": "a\nb"}]}


def test_speech_skips_citations_and_ruby_readings():
    assert tts_text("<b>橋[はし]</b>を渡る[1]。[2, 3]") == "はしを渡る。"
    assert strip_html("<ruby>平定<rt>へいてい</rt></ruby>した") == "平定した"


def test_anki_search_terms_are_escaped():
    assert anki.esc('a_b*c"d\\') == 'a\\_b\\*c\\"d\\\\' and anki.esc_dupe("a_b*c") == "a_b*c"


def test_field_names_match_whole_words():
    cfg = fieldroles.guess(["Word", "Topic", "Picture", "WordAudio", "IsHidden"], [{}, {}])
    assert {name: f["role"] for name, f in cfg["fields"].items()} == {
        "Word": "text", "Topic": "text", "Picture": "image", "WordAudio": "word_audio", "IsHidden": "text"}
