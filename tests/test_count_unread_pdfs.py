import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
import count_unread_pdfs as cu  # noqa: E402


def _pdftext(root: Path, route: str, code: str, pdfs: list[dict]):
    d = root / "grandgolf" / route / "_pdftext" / code[:2]
    d.mkdir(parents=True)
    (d / f"{code}.json").write_text(json.dumps({"municipality": {"code": code, "name": "テスト市", "prefecture": "テスト県"}, "pdfs": pdfs}, ensure_ascii=False), encoding="utf-8")


def test_unread_is_stored_pdf_without_record(tmp_path):
    pdf = lambda u, text: {"url": u, "title": "題", "text": text, "text_len": len(text)}
    _pdftext(tmp_path / "survey", "weekly_pdf_a", "11201", [pdf("https://x/read.pdf", "グラウンドゴルフ"), pdf("https://x/new.pdf", "グラウンド・ゴルフ大会 グランドゴルフ")])
    _pdftext(tmp_path / "survey", "weekly_pdf_b", "11201", [pdf("https://x/new.pdf", "重複は1件")])
    ex = tmp_path / "extract" / "grandgolf"
    ex.mkdir(parents=True)
    (ex / "11201.json").write_text(json.dumps({"documents": [{"pdf_url": "https://x/read.pdf"}]}), encoding="utf-8")
    assert cu.read_urls(ex) == {"https://x/read.pdf"}
    pdfs = cu.stored_pdfs(tmp_path / "survey" / "grandgolf")
    assert set(pdfs) == {"https://x/read.pdf", "https://x/new.pdf"}
    assert pdfs["https://x/new.pdf"]["route"] == "weekly_pdf_a"  # 同じURLは最初のrouteを採る
    assert len(cu.GG.findall(pdfs["https://x/new.pdf"]["text"])) == 2
