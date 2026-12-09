from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="TE_", env_file=".env", extra="ignore")
    database_url: SecretStr = SecretStr("postgresql://tronenergy:local-only@localhost:5432/tronenergy")
    redis_url: str = "redis://localhost:6379/0"
    network: Literal["nile", "shasta", "mainnet"] = "nile"
    rpc_url: str = "https://nile.trongrid.io"
    rpc_api_key: SecretStr = SecretStr("")
    # The expected genesis block binds the configured RPC to an operator-verified network.
    genesis_block_id: str = ""
    api_keys: dict[str, str] = {}
    admin_keys: list[str] = []
    internal_token: SecretStr = SecretStr("")
    signer_token: SecretStr = SecretStr("")
    chain_url: str = "http://localhost:8002"
    rental_url: str = "http://localhost:8001"
    signer_url: str = "http://localhost:8003"
    private_key_file: str = ""
    signing_enabled: bool = False
    broadcasting_enabled: bool = False
    max_stake_sun: int = 100_000_000_000
    permission_id: int = 0
    token_contracts: list[str] = []
    duration_options: list[int] = [3600, 86400]
    price_per_million_unit_hour_sun: int = 1_000_000
    quote_ttl_seconds: int = 30
    approval_ttl_seconds: int = 1800
    # Operator-verified metadata; only contracts also in token_contracts are exposed.
    token_metadata: list[dict] = []
    snapshot_ttl_seconds: int = 15
    rpc_timeout: float = 10
    poll_seconds: float = 3
    rate_per_minute: int = 120
    log_level: str = "INFO"
    payments_enabled: bool = False
    payment_receiver_address: str = ""
    payment_start_block: int = -1
    payment_ttl_seconds: int = 600
    payment_max_waiting: int = 100
    payment_scanner_max_lag_seconds: int = 180
    payment_max_order_sun: int = 100_000_000
    payment_poll_seconds: float = 3
    payment_scan_concurrency: int = Field(default=4, ge=1, le=16)
    payment_scan_batch_size: int = Field(default=16, ge=1, le=64)

    @model_validator(mode="after")
    def validate_runtime(self):
        if self.payments_enabled:
            from tronenergy_domain.models import address

            address(self.payment_receiver_address)
            if self.payment_start_block < 0 or not self.genesis_block_id:
                raise ValueError("payments require a verified genesis block ID and an explicit start block")
            if (
                min(
                    self.payment_ttl_seconds,
                    self.payment_max_waiting,
                    self.payment_scanner_max_lag_seconds,
                    self.payment_max_order_sun,
                    self.payment_poll_seconds,
                )
                <= 0
            ):
                raise ValueError("payment limits must be positive")
        if self.network == "mainnet" and (self.signing_enabled or self.broadcasting_enabled):
            raise ValueError("V1 mainnet execution is disabled until testnet acceptance")
        if self.price_per_million_unit_hour_sun <= 0 or self.quote_ttl_seconds <= 0:
            raise ValueError("price and quote TTL must be positive")
        if not self.duration_options or any(x <= 0 for x in self.duration_options):
            raise ValueError("duration options must be positive")
        if self.approval_ttl_seconds <= 0:
            raise ValueError("approval TTL must be positive")
        for token in self.token_metadata:
            if not isinstance(token.get("symbol"), str) or not token["symbol"]:
                raise ValueError("token symbol required")
            if type(token.get("decimals")) is not int or not 0 <= token["decimals"] <= 36:
                raise ValueError("token decimals must be between 0 and 36")
            if token.get("contract_address") not in self.token_contracts:
                raise ValueError("token metadata contract must be allowlisted")
        return self


@lru_cache
def settings():
    return Settings()
