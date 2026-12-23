import os

# Set before anything imports the settings. Nothing listens on port 1, so a unit test cannot reach a real service.
os.environ.update(
    FRAUD_ENVIRONMENT="test",
    FRAUD_DATABASE_URL="postgresql+asyncpg://none:none@127.0.0.1:1/none",
    FRAUD_REDIS_URL="redis://127.0.0.1:1/0",
    FRAUD_BROKER_URL="memory://",
    FRAUD_JWT_KEY="unit-test-signing-key-0123456789abcdef",
    FRAUD_PII_KEY="unit-test-pseudonym-key-0123456789abcdef",
    FRAUD_ML_MODE="off",
    FRAUD_ML_BACKEND="none",
)
