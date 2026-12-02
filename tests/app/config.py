from devadmin import AdminConfig
from devadmin.adapters.tortoise import TortoiseAdapter

config = AdminConfig(
    adapter=TortoiseAdapter(),
    user_model="models.Account",
    login_field="email",
    password_field="password_hash",
    verify_password=lambda plain, hashed: hashed == "hash:" + plain,
    secret_key="test-secret-key-0123456789",
)
