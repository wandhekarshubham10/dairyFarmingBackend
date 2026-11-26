from app.files.routes import _matches_signature, _safe_name


def test_file_signature_validation():
    assert _matches_signature("image/jpeg", b"\xff\xd8\xffabc")
    assert _matches_signature("image/png", b"\x89PNG\r\n\x1a\nmore")
    assert _matches_signature("image/webp", b"RIFF1234WEBPdata")
    assert _matches_signature("application/pdf", b"%PDF-1.7")
    assert not _matches_signature("image/png", b"%PDF-1.7")
    assert not _matches_signature("application/x-msdownload", b"MZ")


def test_file_names_are_safely_reduced():
    assert _safe_name("..\\private\\animal.png") == "animal.png"
    assert "\r" not in _safe_name("name\r\n.pdf")
