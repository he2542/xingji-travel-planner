def register_owner(client):
    settings = client.app.state.settings
    settings.rate_limit_enabled = False
    settings.live_invite_code = 'test-invitation'
    response = client.post('/api/v1/auth/register', json={
        'email': 'owner@example.test', 'password': 'test-only-password', 'username': '测试用户',
        'invite_code': settings.live_invite_code,
    })
    assert response.status_code == 201, response.text
    return response.json()['id']
