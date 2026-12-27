"""技能声明只描述所需能力，执行时仍要检查本轮权限。"""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

SkillTool = Literal["search_mail", "read_mail", "analyze_emails", "read_draft", "save_draft"]


class SkillMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)

    name: str = Field(max_length=64, pattern=r"^[a-z][a-z0-9]*(-[a-z0-9]+)*$")
    description: str = Field(min_length=1, max_length=256, pattern=r"^[^\p{Cc}\p{Zl}\p{Zp}]+$")
    allowed_tools: tuple[SkillTool, ...] = Field(min_length=1)

    @field_validator("description")
    @classmethod
    def check_description(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("用途不能为空")
        return value.strip()

    @field_validator("allowed_tools")
    @classmethod
    def unique_tools(cls, names: tuple[SkillTool, ...]) -> tuple[SkillTool, ...]:
        if len(names) != len(set(names)):
            raise ValueError("工具名不能重复")
        return names

    def catalog_entry(self) -> dict[str, str]:
        return {"name": self.name, "description": self.description}


class Skill(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)

    metadata: SkillMetadata
    body: str = Field(min_length=1)

    @field_validator("body")
    @classmethod
    def check_body(cls, value: str) -> str:
        if not value.strip() or "\0" in value:
            raise ValueError("正文不能为空或含空字符")
        return value
