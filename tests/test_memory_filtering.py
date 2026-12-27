import pytest

from mailagent_desktop.memory.filtering import eligible

QUOTE = "我喜欢用表格展示招聘信息"


@pytest.mark.parametrize("blocked", [
    "不要记住这条", "请别把这件事记下来", "不必保存", "请勿记录", "Don't remember this",
    "验证码123456", "密码是测试值", "API key: demo-value", "token=example", "授权码：abc",
    '我的配置是 {"token": "example"}', "密码abcdef", "access_token abcdefgh",
    "银行卡号 6222021234567890123", "4111 1111 1111 1111", "sk-example123456789", "Bearer example12345",
])
def test_reject_credentials_and_opt_out_in_either_input(blocked):
    assert not eligible(blocked)


@pytest.mark.parametrize(("question", "text"), [
    ("从今天起，请记住\n我偏好“简短”回复", "从今天起默认简短回复"),
    ("这次我想补充一下，以后我不想看广告了", "不展示广告"),
    ("工作邮箱是 hr@example.test，项目号 1234567890123456", "工作邮箱 hr@example.test\n项目 1234567890123456"),
    ("我喜欢看 token budget 和密码管理器的文章", "关注 token 用量和密码管理器"),
    ("请记住我的编号是123456", "123456"),
    ("请特别记住我用 password manager 管理登录信息", "使用密码管理器"),
    ("请记住" + QUOTE + "这件事", QUOTE),
])
def test_suggestion_can_summarize(question, text):
    assert eligible(question) and eligible(text)
