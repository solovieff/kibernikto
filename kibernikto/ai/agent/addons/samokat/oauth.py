from kibernikto.oauth import OAuthProvider

SAMOKAT = OAuthProvider(
    name='samokat',
    issuer='https://auth.samokat.ru',
    authorize_url='https://auth.samokat.ru/oauth2/authorize',
    token_url='https://auth.samokat.ru/oauth2/token',
    resource='https://ai.samokat.ru/mcp',
    scopes=('mcp.samokat.showcase:view',),
    notice='Самокат: чтение каталога, адресов и способов оплаты. Без изменения корзины и оплаты.',
)
