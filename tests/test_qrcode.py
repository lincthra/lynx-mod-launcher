import pytest

from lynxlauncher.qrcode import QR, svg


def test_svg_shape():
    out = svg("http://100.101.102.103:47823/")
    assert out.startswith("<svg") and 'viewBox="0 0 37 37"' in out  # version 3 + border


@pytest.mark.parametrize("text", ["http://100.101.102.103:47823/", "http://cachylynx.tail1234.ts.net:47823/",
                                  "https://cachylynx.tail1234.ts.net/", "A", "x" * 150])
def test_codes_decode(text):
    cv2 = pytest.importorskip("cv2")
    np = pytest.importorskip("numpy")
    q = QR(text)
    border, scale = 4, 8
    n = q.size + 2 * border
    img = np.full((n, n), 255, np.uint8)
    for y in range(q.size):
        for x in range(q.size):
            if q.modules[y][x]:
                img[y + border, x + border] = 0
    img = cv2.resize(img, (n * scale, n * scale), interpolation=cv2.INTER_NEAREST)
    value, _, _ = cv2.QRCodeDetector().detectAndDecode(img)
    assert value == text


def test_too_long():
    with pytest.raises(ValueError):
        QR("x" * 400)
