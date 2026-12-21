from candidate_text import build_candidate_text


def test_matching_input_excludes_superseded_narrative_facts_but_keeps_active_voice_fact():
    text = build_candidate_text(
        {
            "current_role": "Data Engineer",
            "skills": ["Python"],
            "parsed_resume_text": "Latest resume: built streaming pipelines",
            "raw_data": {
                "narrative_facts": [
                    {
                        "value": "Old resume project",
                        "source_channel": "vapi",
                        "verification_status": "superseded",
                    },
                    {
                        "value": "Prefers platform engineering",
                        "source_channel": "vapi",
                        "verification_status": "candidate_stated",
                    },
                ]
            },
        }
    )
    assert "Old resume project" not in text
    assert "Prefers platform engineering" in text
    assert "Latest resume: built streaming pipelines" in text
