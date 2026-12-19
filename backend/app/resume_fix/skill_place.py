"""Which group of a categorised skills list a new skill belongs to.

"Kubernetes" joins "Cloud & DevOps: AWS, Docker", never the top of the
section: the group whose name or skills share its family wins.
"""

from __future__ import annotations

import re

_FAMILIES: dict[str, tuple[set[str], set[str]]] = {
    # family: (skills in it, words a group name uses for it)
    "cloud": (
        {
            "aws",
            "azure",
            "gcp",
            "google cloud",
            "docker",
            "kubernetes",
            "k8s",
            "terraform",
            "jenkins",
            "ansible",
            "helm",
            "linux",
            "nginx",
            "ci/cd",
            "github actions",
            "gitlab ci",
            "openshift",
            "prometheus",
            "grafana",
            "cloudformation",
            "lambda",
            "ec2",
            "s3",
            "argocd",
            "bash",
        },
        {
            "cloud",
            "devops",
            "infrastructure",
            "infra",
            "deployment",
            "platforms",
            "platform",
            "ops",
            "containers",
        },
    ),
    "data": (
        {
            "sql",
            "postgresql",
            "postgres",
            "mysql",
            "mongodb",
            "redis",
            "sqlite",
            "oracle",
            "dynamodb",
            "cassandra",
            "elasticsearch",
            "snowflake",
            "bigquery",
            "qdrant",
            "pinecone",
            "neo4j",
            "firebase",
            "supabase",
        },
        {"database", "databases", "db", "storage", "data"},
    ),
    "language": (
        {
            "python",
            "java",
            "javascript",
            "typescript",
            "c",
            "c++",
            "c#",
            "go",
            "golang",
            "rust",
            "kotlin",
            "swift",
            "ruby",
            "php",
            "scala",
            "r",
            "dart",
            "html",
            "css",
        },
        {"language", "languages", "programming"},
    ),
    "framework": (
        {
            "react",
            "angular",
            "vue",
            "django",
            "flask",
            "fastapi",
            "spring",
            "spring boot",
            "node.js",
            "nodejs",
            "express",
            "next.js",
            "nextjs",
            "tailwind",
            "flutter",
            "react native",
            ".net",
            "laravel",
            "graphql",
        },
        {
            "framework",
            "frameworks",
            "libraries",
            "library",
            "web",
            "frontend",
            "backend",
            "stack",
        },
    ),
    "ai": (
        {
            "pytorch",
            "tensorflow",
            "scikit-learn",
            "sklearn",
            "pandas",
            "numpy",
            "langchain",
            "llm",
            "llms",
            "nlp",
            "opencv",
            "keras",
            "hugging face",
            "transformers",
            "rag",
            "machine learning",
            "deep learning",
            "n8n",
            "openai",
            "llamaindex",
            "langgraph",
            "xgboost",
        },
        {
            "ai",
            "ml",
            "machine",
            "learning",
            "genai",
            "science",
            "intelligence",
            "analytics",
            "automation",
        },
    ),
}
_CATCH_ALL = {"tools", "other", "others", "technologies", "technical", "misc", "skills"}


def _family(skill: str) -> str | None:
    key = re.sub(r"\s+", " ", skill.strip().casefold())
    return next(
        (name for name, (skills, _) in _FAMILIES.items() if key in skills), None
    )


def best_group(skill: str, groups: list[tuple[str, str]]) -> int | None:
    """Index of the group ``skill`` joins, from (name, its skills text)
    pairs; None when the list has no groups. With no clear family match a
    catch-all group ("Tools", "Other") wins, then the last group."""
    if not groups:
        return None
    family = _family(skill)
    scores = []
    for index, (name, text) in enumerate(groups):
        name_words = set(re.findall(r"[a-z+#./]+", name.casefold()))
        score = 0
        if family:
            score += 3 * bool(name_words & _FAMILIES[family][1])
            listed = [part.strip() for part in re.split(r"[,|;•·/]", text.casefold())]
            score += sum(1 for part in listed if part and _family(part) == family)
        if not score and name_words & _CATCH_ALL:
            score = 0.5
        scores.append((score, index))
    best = max(scores, key=lambda item: (item[0], item[1]))
    return best[1] if best[0] else len(groups) - 1
