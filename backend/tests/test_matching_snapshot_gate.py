"""Chat profile writes re-match only when structured matching inputs move."""

import asyncio

import candidate_job_matching_service as matching


class _Result:
    def __init__(self, row=None, scalar=None):
        self._row, self._scalar = row, scalar

    def mappings(self):
        return self

    def fetchone(self):
        return self._row

    def scalar(self):
        return self._scalar


class _Db:
    def __init__(self, candidate, batch_hash):
        self.candidate, self.batch_hash = candidate, batch_hash

    async def execute(self, statement, _params=None):
        sql = str(statement)
        if "FROM candidates" in sql:
            return _Result(row=self.candidate)
        if "candidate_preferences" in sql:
            return _Result(row={"preferred_roles": ["Backend Engineer"]})
        return _Result(scalar=self.batch_hash)


def _candidate(**overrides):
    return {
        "id": "c-1",
        "skills": ["Python", "SQL"],
        "experience_years": 3,
        **overrides,
    }


def _hash(candidate):
    return matching._matching_snapshot_hash(
        {**candidate, "_prefs_row": {"preferred_roles": ["Backend Engineer"]}}
    )


def test_prose_only_change_does_not_rematch():
    candidate = _candidate(raw_data={"profile_writer": {"summary": "rewritten"}})
    db = _Db(candidate, _hash(_candidate()))
    assert (
        asyncio.run(matching.matching_inputs_differ_from_latest_batch(db, "c-1"))
        is False
    )


def test_skill_change_rematches():
    db = _Db(_candidate(skills=["Python", "SQL", "Go"]), _hash(_candidate()))
    assert (
        asyncio.run(matching.matching_inputs_differ_from_latest_batch(db, "c-1"))
        is True
    )


def test_no_batch_or_lookup_failure_fails_open():
    assert (
        asyncio.run(
            matching.matching_inputs_differ_from_latest_batch(
                _Db(_candidate(), None), "c-1"
            )
        )
        is True
    )

    class _Broken:
        async def execute(self, *_args, **_kwargs):
            raise RuntimeError("db down")

    assert (
        asyncio.run(matching.matching_inputs_differ_from_latest_batch(_Broken(), "c-1"))
        is True
    )
