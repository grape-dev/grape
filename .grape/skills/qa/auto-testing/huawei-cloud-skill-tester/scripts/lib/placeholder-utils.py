#!/usr/bin/env python3
import re
import os

_REGION = os.environ.get('HUAWEI_REGION', 'cn-north-4')


def _repl_escape(s):
    return s.replace('\\', '\\\\')


def _posix(s):
    s = s.replace('\\', '/')
    if len(s) >= 2 and s[1] == ':':
        s = '/' + s[0].lower() + s[2:]
    return s


def replace_placeholders(text, skill_dir):
    text = re.sub(r'--cli-region=\{(?:region|cli_region|location)\}', '--cli-region=' + _REGION, text)
    text = re.sub(r'\{region\}|\{cli_region\}|\{location\}', _REGION, text)
    text = re.sub(r'<region>|<cli-region>|<location>', _REGION, text)
    text = re.sub(r"/path/to/[^\s\"']*", _posix(skill_dir), text)
    text = re.sub(r"<skill[-_]?path>|<your-skill>|/your-skill[^\s\"']*|/target/skill[^\s\"']*|/skills-folder[^\s\"']*", _posix(skill_dir), text)
    text = re.sub(r"\./[^\s\"']*skill[^\s\"']*", _posix(skill_dir), text)
    text = re.sub(r'\{id\}|\{instance_id\}|\{server_id\}|\{vpc_id\}|\{subnet_id\}|\{flavor_id\}|\{image_id\}|\{config_id\}', 'test-placeholder', text)
    text = re.sub(r'<id>|<instance_id>|<server_id>|<vpc_id>|<subnet_id>|<flavor_id>|<image_id>|<config_id>', 'test-placeholder', text)
    text = re.sub(r'\s*\[--key=value[^\]]*\]', '', text)
    text = re.sub(r'\s*\[options\]', '', text)
    text = re.sub(r'\s*\[[^\]]*\.\.\.\s*\]', '', text)
    text = re.sub(r'--cli-region=\s*(?=\s|$)', '', text)
    text = re.sub(r'\s{2,}', ' ', text)
    return text.strip()
