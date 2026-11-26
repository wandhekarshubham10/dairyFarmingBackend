from app.authentication.security import create_session_token, decode_session_token, hash_password, verify_password


def test_password_hash_and_verification():
    password_hash = hash_password('StrongPassword1!')
    assert verify_password('StrongPassword1!', password_hash)
    assert not verify_password('WrongPassword', password_hash)


def test_session_contains_farm_and_role():
    token = create_session_token('user-1', 'farm-1', 'admin')
    payload = decode_session_token(token)
    assert payload['sub'] == 'user-1'
    assert payload['farm_id'] == 'farm-1'
    assert payload['role'] == 'admin'
