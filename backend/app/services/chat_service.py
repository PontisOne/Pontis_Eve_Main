"""Chat orchestration extracted from the legacy server boundary.

The orchestration receives its dependencies through ChatRuntime.
"""
from dataclasses import dataclass
from typing import Any
from app.services import chat_context_service as _chat_context


def _authoritative_opportunity_type(candidate: dict, normalize: Any) -> str:
    """Use stored candidate data, never chat-text inference, for filtering."""
    preferences = candidate.get("_prefs_row") or {}
    value = candidate.get("opportunity_type") or preferences.get("opportunity_type")
    if not value:
        from profile_strength_service import get_canonical_preferences

        value = get_canonical_preferences(candidate, candidate.get("_prefs_row")).get(
            "opportunity_type"
        )
    return normalize(value) or "jobs"

REQUIRED_RUNTIME_NAMES = frozenset(['CHAT_WINDOW_SIZE', 'ChatRequest', 'ChatResponse', 'EVE_SYSTEM_TEMPLATE', 'GROQ_MODEL', 'HTTPException', 'Header', 'SessionLocal', 'profile', '_CANONICAL_PREFERENCE_LABELS', '_CONTRADICTORY_PROFILE_COMPLETION_RE', '_acknowledge_candidate_reply', '_advance_voice_intake_from_chat', '_authoritative_chat_topic', '_authorize_candidate', '_build_authoritative_missing_questions', '_build_profile_completion_guidance', '_build_profile_context', '_build_voice_intake_resume', '_certification_extraction_updates', '_certification_question', '_chat_cache_decision', '_chat_profile_preflight', '_duplicate_profile_update', '_education_duplicate', '_education_extraction_updates', '_education_question', '_effective_profile_strength_percent', '_existing_profile_list', '_extract_multi_field_updates_from_answer', '_extract_preferred_roles_from_message', '_extract_profile_updates', '_format_jobs_for_context', '_format_voice_intake_resume_context', '_get_candidate_profile_payload', '_get_candidate_row', '_incomplete_new_chat_experience', '_is_acknowledgement_only', '_is_job_search_request', '_is_preference_update_with_job_search', '_load_chat_window', '_load_intake_ledger', '_log_groq_chat_diagnostic', '_log_groq_chat_exception', '_merge_profile_updates', '_missing_canonical_preference_fields', '_normalize_for_frontend', '_normalize_opportunity_type', '_obvious_certification_duplicate', '_obvious_education_duplicate', '_obvious_skill_duplicate', '_persist_chat_profile_update_background', '_record_demonstrated_skill_usage', '_replace_generic_profile_update_reply', '_route_authoritative_chat_answer', '_sanitize_profile_completion_claim', '_save_chat_window', '_skills_extraction_updates', '_skills_question', '_update_preferred_roles', '_validate_chat_profile_updates', '_validate_profile_question_reply', '_voice_intake_completed_for_matching', 'candidate_visible_where', 'extract_profile_field', 'json', 'logger', 'openai_client', 're', 'text', 'uuid'])
REQUIRED_RUNTIME_NAMES -= frozenset({'_authoritative_chat_topic', '_route_authoritative_chat_answer', '_certification_question', '_skills_question', '_education_question', '_validate_chat_profile_updates', '_replace_generic_profile_update_reply', '_validate_profile_question_reply', '_sanitize_profile_completion_claim', '_CONTRADICTORY_PROFILE_COMPLETION_RE'})
REQUIRED_RUNTIME_NAMES |= frozenset({'_refresh_stale_candidate_job_scores'})
REQUIRED_RUNTIME_NAMES |= frozenset({'_candidate_recommendations_are_stale'})

@dataclass(frozen=True)
class ChatRuntime:
    values: dict[str, Any]

    def __getattr__(self, name: str) -> Any:
        try:
            return self.values[name]
        except KeyError as exc:
            raise AttributeError(name) from exc

@dataclass(frozen=True)
class ChatDependencies:
    """Compatibility adapter retained for the first extraction test contract."""
    handler: Any

async def _handle_chat_impl(request: Any, authorization: str | None, runtime: ChatRuntime):
    if not request.messages:
        raise runtime.HTTPException(status_code=400, detail='messages is empty')
    if request.candidate_id:
        runtime._authorize_candidate(request.candidate_id, authorization)
    last_user = next((m for m in reversed(request.messages) if m.role == 'user'), None)
    if not last_user:
        raise runtime.HTTPException(status_code=400, detail='No user message provided')
    profile_context = 'No profile loaded yet.'
    missing_fields: list = []
    persisted_window: list[dict] = []
    voice_resume: dict | None = None
    frontend_profile: dict | None = None
    candidate_row_for_edit: dict | None = None
    missing_preference_fields: list[str] = []
    current_eligible_questions: list[dict] = []
    if request.candidate_id:
        try:
            row = await runtime._get_candidate_row(request.candidate_id)
            candidate_row_for_edit = row
            raw_data = row.get('raw_data') or {}
            if isinstance(raw_data, str):
                try:
                    raw_data = runtime.json.loads(raw_data)
                except Exception:
                    raw_data = {}
            frontend_profile = runtime._normalize_for_frontend(row)
            frontend_profile['raw_data'] = raw_data
            async with runtime.SessionLocal() as db:
                prefs_result = await db.execute(runtime.text('SELECT * FROM candidate_preferences WHERE candidate_id = :cid LIMIT 1'), {'cid': request.candidate_id})
                prefs_row = prefs_result.mappings().fetchone()
            candidate_row_for_edit['_prefs_row'] = dict(prefs_row) if prefs_row else None
            frontend_profile['_prefs_row'] = dict(prefs_row) if prefs_row else None
            frontend_profile['missing_questions'] = await runtime._build_authoritative_missing_questions(row, frontend_profile['_prefs_row'])
            current_eligible_questions = list(frontend_profile['missing_questions'])
            profile_context, missing_fields = runtime._build_profile_context(frontend_profile)
            missing_preference_fields = runtime._missing_canonical_preference_fields(row, frontend_profile['_prefs_row'])
            missing_fields.extend((runtime._CANONICAL_PREFERENCE_LABELS[field] for field in missing_preference_fields))
            voice_resume = frontend_profile.get('voice_intake_resume') or runtime._build_voice_intake_resume(frontend_profile)
            if voice_resume:
                profile_context += '\n\nVOICE INTAKE RESUME:\n' + runtime._format_voice_intake_resume_context(voice_resume)
            ledger = await runtime._load_intake_ledger(request.candidate_id)
            if ledger:
                answered = [item['topic_id'] for item in ledger if item['status'] == 'ANSWERED']
                partial = [item['topic_id'] for item in ledger if item['status'] == 'PARTIALLY_ANSWERED']
                pending = [item['topic_id'] for item in ledger if item['status'] == 'ASKED']
                profile_context += f"\n\nAUTHORITATIVE INTAKE LEDGER:\n- Answered topics: {', '.join(answered) or 'None'}\n- Partially answered topics: {', '.join(partial) or 'None'}\n- Pending topics: {', '.join(pending) or 'None'}\nNever ask an ANSWERED topic again. A PARTIALLY_ANSWERED topic may only receive a targeted follow-up. Never re-ask a PENDING topic; wait for the candidate to answer it."
            persisted_window = await runtime._load_chat_window(request.candidate_id)
        except runtime.HTTPException:
            pass
    incoming = [{'role': m.role, 'content': m.content} for m in request.messages]
    if persisted_window and incoming:
        incoming_set = {(m['role'], m['content']) for m in incoming}
        combined = [m for m in persisted_window if (m['role'], m['content']) not in incoming_set] + incoming
    else:
        combined = incoming
    authoritative_topic = _chat_context._authoritative_chat_topic(combined, voice_resume)
    authoritative_updates = _chat_context._route_authoritative_chat_answer(authoritative_topic, last_user.content)
    certification_extraction_updates: dict | None = None
    certification_duplicate_existing: str | None = None
    skills_extraction_updates: dict | None = None
    skills_duplicate_existing: str | None = None
    education_extraction_updates: dict | None = None
    education_duplicate_existing: str | None = None
    if request.candidate_id and candidate_row_for_edit:
        if authoritative_topic == 'certifications':
            existing_certification = runtime._obvious_certification_duplicate(candidate_row_for_edit, last_user.content)
            if existing_certification:
                certification_duplicate_existing = existing_certification
                authoritative_updates = None
            else:
                certification_question = _chat_context._certification_question(combined)
                try:
                    extraction = await runtime.extract_profile_field(target_field='certifications', candidate_response=last_user.content, suggested_question=certification_question, relevant_context={'existing_certifications': runtime._existing_profile_list(candidate_row_for_edit, 'certifications')}, candidate_id=request.candidate_id, session_id=request.session_id)
                    certification_extraction_updates = runtime._certification_extraction_updates(extraction)
                except Exception:
                    runtime.logger.exception('[chat-certification] extraction failed')
                    certification_extraction_updates = None
                authoritative_updates = None
        if authoritative_topic == 'skills':
            existing_skill = runtime._obvious_skill_duplicate(candidate_row_for_edit, last_user.content)
            if existing_skill:
                skills_duplicate_existing = existing_skill
            else:
                skills_question = _chat_context._skills_question(combined)
                try:
                    extraction = await runtime.extract_profile_field(target_field='skills', candidate_response=last_user.content, suggested_question=skills_question, relevant_context={'existing_skills': runtime._existing_profile_list(candidate_row_for_edit, 'skills')}, candidate_id=request.candidate_id, session_id=request.session_id)
                    skills_extraction_updates = runtime._skills_extraction_updates(extraction)
                except Exception:
                    runtime.logger.exception('[chat-skills] extraction failed')
                    skills_extraction_updates = None
                authoritative_updates = None
        if authoritative_topic == 'education':
            education_duplicate_existing = runtime._obvious_education_duplicate(candidate_row_for_edit, last_user.content)
            if not education_duplicate_existing:
                education_question = _chat_context._education_question(combined)
                try:
                    extraction = await runtime.extract_profile_field(target_field='education', candidate_response=last_user.content, suggested_question=education_question, relevant_context={'existing_education': candidate_row_for_edit.get('education') or []}, candidate_id=request.candidate_id, session_id=request.session_id)
                    education_extraction_updates = runtime._education_extraction_updates(extraction)
                except Exception:
                    runtime.logger.exception('[chat-education] extraction failed')
                    education_extraction_updates = None
            authoritative_updates = None
        runtime.logger.info('[eve-cache-flow] candidate=%s cache_checked=true evaluating_profile_update=true', request.candidate_id)
        preflight = runtime.profile.preflight(last_user.content, candidate_row_for_edit, combined)
        cache_decision = runtime.profile.cache_decision(preflight, candidate_row_for_edit, authoritative_topic)
        if cache_decision['status'] == 'HANDLED_DETERMINISTICALLY' and authoritative_topic not in {'certifications', 'skills', 'education'}:
            updates = cache_decision['updates']
            persistence_failed = False
            if updates:
                try:
                    await runtime._persist_chat_profile_update_background(request.candidate_id, updates)
                except Exception:
                    persistence_failed = True
            reply = runtime._acknowledge_candidate_reply(last_user.content, cache_decision['reply'])
            if updates and (not persistence_failed) and not updates.get('profile_deletions'):
                reply += ' I’ve saved that to your profile.'
            elif persistence_failed:
                reply += ' I couldn’t save that update yet, so your profile is unchanged. Please try again.'
            runtime.logger.info('[eve-cache-flow] candidate=%s decision=handled_before_llm confidence=high updates=%s', request.candidate_id, bool(updates))
            try:
                await runtime._save_chat_window(request.candidate_id, request.session_id, combined + [{'role': 'assistant', 'content': reply}])
            except Exception as e:
                runtime.logger.warning('Chat history persistence failed for candidate %s: %s', request.candidate_id, e)
            return runtime.ChatResponse(reply=reply, session_id=request.session_id, profile_updates=updates)
        if cache_decision['status'] == 'SEND_TO_LLM':
            runtime.logger.info('[eve-cache-flow] candidate=%s decision=%s confidence=%.2f topic=%s reasons=%s', request.candidate_id, cache_decision['status'], cache_decision['confidence'], cache_decision['topic'], ','.join(cache_decision['confidence_reasons']))
    if runtime.re.search('\\b(?:what|which)\\s+(?:else\\s+)?(?:is|are)\\s+(?:still\\s+)?missing\\b|\\b(?:ask|show|tell)\\s+me\\s+(?:the\\s+)?(?:missing|remaining|unanswered)\\b|\\bbring\\s+my\\s+profile\\s+to\\s+100%\\b', last_user.content, runtime.re.IGNORECASE):
            questions = [item.get('question') for item in current_eligible_questions if item.get('question')]
            if questions:
                if len(questions) == 1:
                    reply = f'Sure � the next detail I need is: {questions[0]}'
                else:
                    reply = 'Sure � here are the remaining details I need:\n' + '\n'.join((f'{index}. {question}' for index, question in enumerate(questions, 1)))
                await runtime._save_chat_window(request.candidate_id, request.session_id, combined + [{'role': 'assistant', 'content': reply}])
                runtime.logger.info('[eve-cache-flow] candidate=%s decision=answered_from_missing_questions count=%d', request.candidate_id, len(questions))
                return runtime.ChatResponse(reply=reply, session_id=request.session_id)
            reply = 'You�ve covered the details I currently need for your profile. If you�d like, we can refine any section or add more context.'
            await runtime._save_chat_window(request.candidate_id, request.session_id, combined + [{'role': 'assistant', 'content': reply}])
            return runtime.ChatResponse(reply=reply, session_id=request.session_id)
    job_context = ''
    if request.candidate_id and runtime._is_job_search_request(last_user.content):
        try:
            candidate_row = await runtime._get_candidate_row(request.candidate_id)
            if not runtime._voice_intake_completed_for_matching(candidate_row):
                job_context = '\n\nPersonalized job recommendations are unavailable until you complete Voice Intake.'
                raise runtime.HTTPException(status_code=409, detail='Voice Intake must be completed before personalized recommendations are available.')
            if runtime._is_preference_update_with_job_search(last_user.content):
                new_roles = await runtime._extract_preferred_roles_from_message(last_user.content, request.candidate_id, request.session_id)
                if new_roles:
                    await runtime._update_preferred_roles(request.candidate_id, new_roles)
                    candidate_row = await runtime._get_candidate_row(request.candidate_id)
                    from candidate_job_matching_service import refresh_candidate_job_matches
                    await refresh_candidate_job_matches(request.candidate_id, candidate_row, runtime.SessionLocal)
                    runtime.logger.info('[chat] Re-ran matching after preference update for candidate %s', request.candidate_id)
                else:
                    candidate_row = await runtime._get_candidate_row(request.candidate_id)
            else:
                candidate_row = await runtime._get_candidate_row(request.candidate_id)
            if await runtime._effective_profile_strength_percent(request.candidate_id, candidate_row) < 90:
                job_context = '\n\nJob matches are unavailable until Profile Strength reaches 90%.'
                raise runtime.HTTPException(status_code=403, detail='Profile Strength below job visibility threshold')
            opportunity_type = _authoritative_opportunity_type(
                candidate_row,
                runtime._normalize_opportunity_type,
            )
            async with runtime.SessionLocal() as db:
                recommendations_stale = await runtime._candidate_recommendations_are_stale(
                    db, request.candidate_id
                )
            if recommendations_stale:
                from candidate_job_matching_service import refresh_candidate_job_matches

                refreshed = await refresh_candidate_job_matches(
                    request.candidate_id, candidate_row, runtime.SessionLocal
                )
                if refreshed is False:
                    job_context = "\n\nJob recommendations are being refreshed; please try again shortly."
                    raise runtime.HTTPException(status_code=409, detail="Recommendations are refreshing")
            await runtime._refresh_stale_candidate_job_scores(
                request.candidate_id,
                candidate_row,
                runtime.SessionLocal,
                opportunity_type=opportunity_type,
            )
            async with runtime.SessionLocal() as db:
                count_row = await db.execute(runtime.text('SELECT COUNT(*) FROM candidate_job_recommendations WHERE candidate_id = :cid'), {'cid': request.candidate_id})
                rec_count = count_row.scalar() or 0
            if rec_count == 0:
                from candidate_job_matching_service import refresh_candidate_job_matches
                await refresh_candidate_job_matches(request.candidate_id, candidate_row, runtime.SessionLocal)
            from candidate_job_matching_service import stored_recommendation_experience_eligibility
            async with runtime.SessionLocal() as db:
                eligible_ids = [
                    str(row[0])
                    for row in (
                        await db.execute(
                            runtime.text(
                                f"""
                                SELECT cjr.id, jd.title, jd.description, jd.requirements,
                                       jd.skills, jd.skills_required, jd.experience_required
                                FROM candidate_job_recommendations cjr
                                JOIN job_descriptions jd ON jd.id = cjr.job_id
                                WHERE cjr.candidate_id = :cid
                                  AND cjr.hidden_at IS NULL
                                  AND COALESCE(jd.opportunity_type, 'jobs') = :opportunity_type
                                  AND {runtime.candidate_visible_where('jd')}
                                """
                            ),
                            {
                                'cid': request.candidate_id,
                                'opportunity_type': opportunity_type,
                            },
                        )
                    ).fetchall()
                    if stored_recommendation_experience_eligibility(
                        candidate_row,
                        {
                            'title': row[1],
                            'description': row[2],
                            'requirements': row[3],
                            'skills': row[4],
                            'skills_required': row[5],
                            'experience_required': row[6],
                        },
                    )['eligible']
                ]
                rows = await db.execute(
                    runtime.text(
                        f"""
                        SELECT cjr.match_score, jd.title, jd.company_name,
                               jd.location, jd.salary_range, jd.description
                        FROM candidate_job_recommendations cjr
                        LEFT JOIN job_descriptions jd ON jd.id = cjr.job_id
                        WHERE cjr.candidate_id = :cid
                          AND cjr.hidden_at IS NULL
                          AND cjr.id = ANY(CAST(:eligible_ids AS uuid[]))
                          AND COALESCE(jd.opportunity_type, 'jobs') = :opportunity_type
                          AND {runtime.candidate_visible_where('jd')}
                        ORDER BY cjr.recommendation_rank ASC NULLS LAST,
                                 cjr.match_score DESC NULLS LAST
                        LIMIT 10
                        """
                    ),
                    {
                        'cid': request.candidate_id,
                        'eligible_ids': eligible_ids,
                        'opportunity_type': opportunity_type,
                    },
                )
                job_rows = rows.mappings().fetchall()
            jobs = [{'title': r['title'] or '', 'company': r['company_name'] or '', 'location': r['location'] or '', 'salary': r['salary_range'] or '', 'description': r['description'] or '', 'match_score': float(r['match_score']) if r['match_score'] is not None else None} for r in job_rows]
            job_context = '\n\nREAL JOB MATCHES FROM DATABASE:\n' + runtime._format_jobs_for_context(jobs)
            runtime.logger.info('[chat] Injected %d real job matches for candidate %s', len(jobs), request.candidate_id)
        except runtime.HTTPException as e:
            if e.status_code not in (403, 409):
                runtime.logger.warning('[chat] Job retrieval failed for candidate %s: %s', request.candidate_id, e)
                job_context = '\n\nJob search attempted but no results could be retrieved at this time.'
        except Exception as e:
            runtime.logger.warning('[chat] Job retrieval/matching failed for candidate %s: %s', request.candidate_id, e)
            job_context = '\n\nJob search attempted but no results could be retrieved at this time.'
    system_prompt = runtime.EVE_SYSTEM_TEMPLATE.format(profile_context=profile_context + job_context, missing_fields=', '.join(missing_fields) if missing_fields else 'None', profile_completion_guidance=runtime._build_profile_completion_guidance(frontend_profile) if frontend_profile else 'No profile loaded.')
    messages = [{'role': 'system', 'content': system_prompt}] + combined[-runtime.CHAT_WINDOW_SIZE:]
    groq_diagnostic_request_id = str(runtime.uuid.uuid4())
    groq_request_kwargs = {'model': runtime.GROQ_MODEL, 'messages': messages, 'temperature': 0.2, '_telemetry': {'workflow': 'chat_generation', 'function_name': 'chat', 'candidate_id': request.candidate_id, 'endpoint': '/api/chat', 'session_id': request.session_id, 'request_id': groq_diagnostic_request_id}}
    runtime._log_groq_chat_diagnostic(groq_diagnostic_request_id, groq_request_kwargs)
    runtime.logger.info('[eve-cache-flow] candidate=%s decision=send_to_llm reason=no_deterministic_preflight', request.candidate_id or 'anonymous')
    try:
        resp = await runtime.openai_client.chat.completions.create(**groq_request_kwargs)
        raw_reply = resp.choices[0].message.content or ''
    except Exception as e:
        runtime._log_groq_chat_exception(e, groq_diagnostic_request_id)
        runtime.logger.exception('LLM chat failure')
        clarification = 'I�m unable to determine the right profile section safely right now. Which section should I update?'
        if request.candidate_id:
            try:
                await runtime._save_chat_window(request.candidate_id, request.session_id, combined + [{'role': 'assistant', 'content': clarification}])
            except Exception as history_error:
                runtime.logger.warning('Chat history persistence failed for candidate %s: %s', request.candidate_id, history_error)
        runtime.logger.info('[eve-cache-flow] candidate=%s decision=ASK_CLARIFICATION confidence=0.00 source=llm_unavailable', request.candidate_id or 'anonymous')
        return runtime.ChatResponse(reply=clarification, session_id=request.session_id)
    clean_reply, profile_updates = runtime.profile.extract_updates(raw_reply, last_user.content)
    if authoritative_topic == 'certifications':
        if certification_duplicate_existing:
            clean_reply = f'I already have {certification_duplicate_existing} in your certifications. Would you like me to update it or keep it and add a separate entry?'
            profile_updates = None
        elif certification_extraction_updates:
            profile_updates = certification_extraction_updates
        else:
            profile_updates = dict(profile_updates or {})
            profile_updates.pop('certifications', None)
            profile_updates = profile_updates or None
    if authoritative_topic == 'skills':
        if skills_duplicate_existing:
            clean_reply = f'I already have {skills_duplicate_existing} in your skills. Would you like me to update it or keep it as it is?'
            profile_updates = None
        elif skills_extraction_updates:
            profile_updates = skills_extraction_updates
        else:
            profile_updates = dict(profile_updates or {})
            profile_updates.pop('skills', None)
            profile_updates = profile_updates or None
    if authoritative_topic == 'education':
        if education_duplicate_existing:
            clean_reply = f'I already have your {education_duplicate_existing} in your education profile. Would you like me to update it or add a separate qualification?'
            profile_updates = None
        elif education_extraction_updates:
            profile_updates = education_extraction_updates
        else:
            profile_updates = dict(profile_updates or {})
            profile_updates.pop('education', None)
            profile_updates = profile_updates or None
    if authoritative_updates:
        profile_updates = authoritative_updates
    acknowledgement_only = runtime._is_acknowledgement_only(last_user.content)
    if acknowledgement_only:
        profile_updates = None
    if not acknowledgement_only and (not authoritative_updates) and (authoritative_topic not in {'certifications', 'skills', 'education'}) and request.candidate_id and (missing_fields or missing_preference_fields) and last_user.content.strip():
        candidate_text = last_user.content
        if not candidate_text.startswith('[PROFILE_QUESTION]'):
            try:
                multi_updates = await runtime._extract_multi_field_updates_from_answer(candidate_text, missing_fields + missing_preference_fields, request.candidate_id, request.session_id)
                if multi_updates:
                    profile_updates = runtime._merge_profile_updates(profile_updates or {}, multi_updates) or None
            except Exception as _e:
                runtime.logger.warning('[chat-multi-field] merge failed: %s', _e)
    profile_updates, input_problems = _chat_context._validate_chat_profile_updates(profile_updates)
    if input_problems:
        clean_reply = 'I can help with that, but I need a little more detail: ' + ' '.join(dict.fromkeys(input_problems))
    duplicate_update = None
    if authoritative_topic == 'education' and profile_updates:
        for entry in profile_updates.get('education') or []:
            if isinstance(entry, dict) and runtime._education_duplicate(candidate_row_for_edit or {}, entry):
                duplicate_update = ('education', str(entry.get('degree') or 'education'))
                break
    else:
        duplicate_update = runtime.profile.duplicate_update(candidate_row_for_edit or {}, profile_updates)
    if duplicate_update:
        section, existing_value = duplicate_update
        clean_reply = f'Thanks for sharing that. I already have {existing_value} in your {section}. Would you like me to update/replace the existing information, or keep it and add this as a separate entry?'
        profile_updates = None
    incomplete_experience = runtime.profile.incomplete_experience(profile_updates, candidate_row_for_edit)
    if incomplete_experience:
        profile_updates = dict(profile_updates or {})
        profile_updates.pop('work_experience', None)
        profile_updates = profile_updates or None
        clean_reply = 'Before I add that work experience, please share the ' + ', '.join(incomplete_experience[:-1]) + (' and ' if len(incomplete_experience) > 1 else '') + incomplete_experience[-1] + '.'
    if profile_updates and request.candidate_id:
        try:
            await runtime._persist_chat_profile_update_background(request.candidate_id, profile_updates)
        except Exception:
            runtime.logger.exception('[chat-update] synchronous persistence failed for candidate=%s', request.candidate_id)
            clean_reply += ' I couldn’t save that update yet, so your profile is unchanged. Please try again.'
    clean_reply = _chat_context._replace_generic_profile_update_reply(clean_reply, profile_updates)
    if frontend_profile is not None:
        clean_reply = _chat_context._validate_profile_question_reply(clean_reply, current_eligible_questions)
    if request.candidate_id and frontend_profile:
        try:
            await runtime._record_demonstrated_skill_usage(request.candidate_id, frontend_profile.get('skills') or frontend_profile.get('keySkills') or [], last_user.content, 'eve_chat')
        except Exception as e:
            runtime.logger.warning('Chat demonstrated-skill persistence failed: %s', e)
    if request.candidate_id:
        try:
            await runtime._advance_voice_intake_from_chat(request.candidate_id, last_user.content, request.session_id)
        except Exception as e:
            runtime.logger.warning('Chat voice intake advance failed: %s', e)
    if request.candidate_id and _chat_context._CONTRADICTORY_PROFILE_COMPLETION_RE.search(clean_reply):
        try:
            authoritative_profile = await runtime._get_candidate_profile_payload(request.candidate_id)
            clean_reply = _chat_context._sanitize_profile_completion_claim(clean_reply, authoritative_profile.get('profile_strength_detail'))
        except Exception as e:
            runtime.logger.warning('Chat completion-claim consistency check failed: %s', e)
    if request.candidate_id:
        clean_combined = [m for m in combined if not (m.get('role') == 'user' and m.get('content', '').startswith('[PROFILE_QUESTION]'))]
        updated_window = clean_combined + [{'role': 'assistant', 'content': clean_reply}]
        try:
            await runtime._save_chat_window(request.candidate_id, request.session_id, updated_window)
        except Exception as e:
            runtime.logger.warning('Chat history persistence failed for candidate %s: %s', request.candidate_id, e)
    return runtime.ChatResponse(reply=clean_reply, session_id=request.session_id, profile_updates=profile_updates)

async def handle_chat(request: Any, authorization: str | None, runtime: ChatRuntime | ChatDependencies):
    if isinstance(runtime, ChatDependencies):
        return await runtime.handler(request, authorization)
    return await _handle_chat_impl(request, authorization, runtime)
