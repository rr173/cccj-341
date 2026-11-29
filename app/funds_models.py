"""Pydantic request models for the exhibition funds ledger.

All amounts are positive integers counted in fen (分 = RMB/100).  Clients that
prefer to work in yuan must convert before sending; the service never accepts
fractional money.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, field_validator


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AccountCreate(StrictModel):
    credential_no: str = Field(min_length=1, max_length=64)

    @field_validator("credential_no")
    @classmethod
    def _credential(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("credential_no must be non-empty")
        return cleaned


class ReceiptCreate(StrictModel):
    receipt_no: str = Field(min_length=1, max_length=100)
    amount: int = Field(gt=0, strict=True)
    initial_credential_no: str = Field(min_length=1, max_length=64)

    @field_validator("receipt_no", "initial_credential_no")
    @classmethod
    def _stripped(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("numbers must be non-empty")
        return cleaned


class TransferCreate(StrictModel):
    transfer_no: str = Field(min_length=1, max_length=100)
    receipt_no: str = Field(min_length=1, max_length=100)
    from_credential_no: str = Field(min_length=1, max_length=64)
    to_credential_no: str = Field(min_length=1, max_length=64)
    amount: int = Field(gt=0, strict=True)

    @field_validator("transfer_no", "receipt_no", "from_credential_no",
                     "to_credential_no")
    @classmethod
    def _stripped(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("numbers must be non-empty")
        return cleaned


class FeeCreate(StrictModel):
    fee_no: str = Field(min_length=1, max_length=100)
    credential_no: str = Field(min_length=1, max_length=64)
    amount: int = Field(gt=0, strict=True)
    note: str | None = Field(default=None, max_length=2000)

    @field_validator("fee_no", "credential_no")
    @classmethod
    def _stripped(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("numbers must be non-empty")
        return cleaned


class ReversalCreate(StrictModel):
    reversal_no: str = Field(min_length=1, max_length=100)

    @field_validator("reversal_no")
    @classmethod
    def _stripped(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("reversal_no must be non-empty")
        return cleaned
