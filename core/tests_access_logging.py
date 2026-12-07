import shlex
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

from django.test import SimpleTestCase
from gunicorn.config import Config
from gunicorn.glogging import Logger


class AccessLogTests(SimpleTestCase):
    def test_gunicorn_service_logs_method_and_path_without_queries_or_referers(self):
        unit_file = Path(__file__).resolve().parents[1] / "deploy" / "gunicorn.service"
        exec_line = next(line for line in unit_file.read_text().splitlines() if line.startswith("ExecStart="))
        args = shlex.split(exec_line)
        config = Config()
        config.set("accesslog", "-")
        config.set("access_log_format", args[args.index("--access-logformat") + 1].replace("%%", "%"))
        logger = Logger(config)
        response = SimpleNamespace(status="302 Found", headers={"Location": "https://client.example/?code=marker"})
        for path, query in (
            ("/oauth/authorize/", "state=marker"),
            ("/accounts/login/", "next=%2Foauth%2Fauthorize%2F%3Fstate%3Dmarker"),
        ):
            with self.subTest(path=path), self.assertLogs("gunicorn.access", level="INFO") as logs:
                logger.access(
                    response,
                    {"Authorization": "Basic marker"},
                    {
                        "REQUEST_METHOD": "POST",
                        "PATH_INFO": path,
                        "QUERY_STRING": query,
                        "RAW_URI": f"{path}?{query}",
                        "SERVER_PROTOCOL": "HTTP/1.1",
                        "HTTP_REFERER": "https://club.example/oauth/authorize/?state=marker",
                    },
                    timedelta(),
                )
            self.assertTrue(f'"POST {path} HTTP/1.1" 302' in logs.output[0])
            self.assertNotIn("marker", logs.output[0])
