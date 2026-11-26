from pydantic import BaseModel, EmailStr, Field, field_validator


class RegisterRequest(BaseModel):
    farm_name: str = Field(min_length=2, max_length=120)
    manager_name: str = Field(min_length=2, max_length=120)
    email: EmailStr
    mobile_number: str = Field(min_length=10, max_length=15)
    password: str = Field(min_length=8, max_length=128)
    confirm_password: str

    @field_validator('confirm_password')
    @classmethod
    def passwords_match(cls, value: str, info) -> str:
        password = info.data.get('password')
        if password and value != password:
            raise ValueError('Passwords do not match')
        return value


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class ForgotPasswordRequest(BaseModel):
    email: EmailStr


class ResetPasswordRequest(BaseModel):
    token: str = Field(min_length=20)
    password: str = Field(min_length=8, max_length=128)


class CreateUserRequest(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    email: EmailStr
    mobile_number: str = Field(min_length=10, max_length=15)
    password: str = Field(min_length=12, max_length=128)
    role: str

    @field_validator('role')
    @classmethod
    def valid_role(cls, value: str) -> str:
        if value not in {'admin', 'viewer'}:
            raise ValueError('Role must be admin or viewer')
        return value
