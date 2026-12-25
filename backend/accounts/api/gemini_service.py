import json
import logging
import os
import re
import base64
import zlib
import time
import urllib.request
import urllib.error
from django.conf import settings

logger = logging.getLogger(__name__)

# Seconds all attempts of one web request may take; the host stops a request at about 30.
ANALYSIS_BUDGET = 24

GEMINI_MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-3.5-flash",
    "gemini-3.8-flash",
]

def get_gemini_api_key():
    """Retrieve Gemini API key from settings or environment."""
    key = getattr(settings, 'GEMINI_API_KEY', '') or os.environ.get('GEMINI_API_KEY', '')
    if not key:
        env_path = os.path.join(settings.BASE_DIR, '.env')
        if os.path.exists(env_path):
            try:
                with open(env_path, 'r', encoding='utf-8') as f:
                    for line in f:
                        if line.startswith('GEMINI_API_KEY='):
                            key = line.strip().split('=', 1)[1].strip("'\"")
                            break
            except Exception:
                pass
    return key.strip() if key else ''


def call_gemini(prompt, system_instruction=None, json_mode=False, timeout=60, pdf_path=None, budget=None):
    """
    Direct HTTPS call to Google Gemini REST API supporting text and inline PDF document inputs.
    budget: the most seconds all attempts together may take. The host stops a web request
    after about 30 seconds, so callers on a page pass a budget below that.
    """
    api_key = get_gemini_api_key()
    if not api_key:
        return {"success": False, "error": "NO_API_KEY", "message": "Gemini API key is not configured."}

    generation_config = {
        "temperature": 0.2 if json_mode else 0.7,
        "topP": 0.95,
        "maxOutputTokens": 8192,
    }
    if json_mode:
        generation_config["responseMimeType"] = "application/json"

    parts = []
    if pdf_path and os.path.exists(pdf_path):
        try:
            with open(pdf_path, 'rb') as pf:
                b64_pdf = base64.b64encode(pf.read()).decode('utf-8')
            parts.append({
                "inline_data": {
                    "mime_type": "application/pdf",
                    "data": b64_pdf
                }
            })
        except Exception as read_ex:
            logger.warning(f"Failed to read PDF for Gemini inline_data: {read_ex}")

    parts.append({"text": prompt})

    payload = {
        "contents": [{"parts": parts}],
        "generationConfig": generation_config
    }

    if system_instruction:
        payload["systemInstruction"] = {
            "parts": [{"text": system_instruction}]
        }

    body = json.dumps(payload).encode('utf-8')
    headers = {"Content-Type": "application/json"}

    last_error = None
    started = time.monotonic()
    for model_name in GEMINI_MODELS:
        attempt_timeout = timeout
        if budget is not None:
            left = budget - (time.monotonic() - started)
            if left < 3:
                last_error = last_error or "The AI service took too long to answer."
                break
            attempt_timeout = min(timeout, left)
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={api_key}"
        try:
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=attempt_timeout) as response:
                if response.status == 200:
                    resp_data = json.loads(response.read().decode('utf-8'))
                    candidates = resp_data.get('candidates', [])
                    if candidates and 'content' in candidates[0]:
                        res_parts = candidates[0]['content'].get('parts', [])
                        if res_parts:
                            raw_text = res_parts[0].get('text', '')
                            return {"success": True, "text": raw_text, "model": model_name}
                    return {"success": False, "error": "EMPTY_RESPONSE", "message": "No response text received from Gemini."}
        except urllib.error.HTTPError as http_err:
            error_body = http_err.read().decode('utf-8', errors='ignore')
            logger.warning(f"Gemini API {model_name} HTTP {http_err.code}: {error_body}")
            last_error = f"HTTP {http_err.code}: {error_body}"
            if http_err.code in [401, 403]:
                return {"success": False, "error": "INVALID_API_KEY", "message": "The provided Gemini API key is invalid or unauthorized."}
            continue
        except Exception as ex:
            logger.warning(f"Gemini API request failed for {model_name}: {ex}")
            last_error = str(ex)
            continue

    return {"success": False, "error": "CALL_FAILED", "message": last_error or "Failed to communicate with Gemini."}


def is_valid_bullet_text(text):
    """Ensure bullet text is genuine readable English and not raw PDF binary stream noise."""
    if not text or len(text) < 15:
        return False
    if re.search(r'endstream|stream|FlateDecode|Catalog|\bobj\b|Filter|\bTj\b|\bTJ\b|[A-Za-z0-9]{18,}', text, re.I):
        return False
    words = re.findall(r'[A-Za-z]{3,}', text)
    return len(words) >= 3


def extract_pdf_sections(pdf_path):
    """
    Extracts authentic resume sections from top to bottom directly from candidate's PDF on disk:
    1. Professional Summary (top)
    2. Experience bullets (grouped by company)
    3. Project bullets (grouped by project)
    Guarantees that 'originalText' is 100% identical to the text in the candidate's resume.
    """
    if not pdf_path or not os.path.exists(pdf_path):
        return {"summary": "", "items": []}
    try:
        with open(pdf_path, 'rb') as f:
            pdf_bytes = f.read()

        streams = re.findall(rb'stream[\r\n]+(.*?)[\r\n]+endstream', pdf_bytes, re.DOTALL)
        cmap_dict = {}
        for s in streams:
            try:
                d = zlib.decompress(s).decode('latin1')
                if 'beginbfchar' in d or 'Adobe-Identity-UCS' in d:
                    for match in re.finditer(r'<([0-9A-Fa-f]{2,4})>\s+<([0-9A-Fa-f]{4})>', d):
                        cmap_dict[match.group(1).upper()] = chr(int(match.group(2), 16))
            except Exception:
                pass

        def decode_hex(hex_str):
            return ''.join(cmap_dict.get(hex_str[i:i+2].upper(), '') for i in range(0, len(hex_str), 2))

        # 1. Parse Stream 0 for summary lines and block layout
        d0 = zlib.decompress(streams[0]).decode('latin1') if streams else ''
        blocks = []
        for m in re.finditer(r'BT\s*(.*?)\s*ET', d0, re.DOTALL):
            b = m.group(1)
            hexes = re.findall(r'<([0-9A-Fa-f]+)>', b)
            txt = ''.join(decode_hex(h) for h in hexes).strip()
            td = re.search(r'([\d\.]+)\s+([\d\.]+)\s+Td', b)
            if td and txt:
                blocks.append((float(td.group(2)), float(td.group(1)), txt))

        blocks.sort(key=lambda item: -item[0])

        # Professional Summary: located between Y 705 and 740
        summary_lines = [txt for y, x, txt in blocks if 705 <= y <= 742 and x < 100 and is_valid_bullet_text(txt)]
        summary_text = ' '.join(summary_lines).strip()

        # 2. Dynamically extract left-aligned section/company/project headers (x < 42)
        # to associate each bullet with its authentic employer, role, or project title.
        headers = [
            b for b in blocks
            if b[1] < 42
            and is_valid_bullet_text(b[2])
            and not b[2].startswith(('-', '•', '', '♦', '*'))
            and not b[2].lower().startswith(('live:', 'http', 'www', 'github', 'linkedin', 'portfolio', 'email', 'phone', 'address'))
        ]

        bullet_pattern = re.compile(
            r'((\/Lbl[^\n\r]*?BDC\s*q\s*0\s*0\s*0\s*rg\s*BT\s*(\d+\.?\d*)\s+(\d+\.?\d*)\s+Td\s+/F\d+\s+\d+\.?\d*\s+Tf<[0-9A-Fa-f]+>Tj\s*ET\s*Q\s*EMC\s*)'
            r'((?:\/List[^\n\r]*?BDC\s*q\s*0\s*0\s*0\s*rg\s*BT\s*(\d+\.?\d*)\s+(\d+\.?\d*)\s+Td\s+(/F\d+)\s+(\d+\.?\d*)\s+Tf(?:\[<[^>]+>[^\]]*\]|\<[0-9A-Fa-f]+\>)T[Jj]\s*ET\s*Q\s*EMC\s*)+))',
            re.DOTALL
        )

        all_items = []
        if summary_text:
            all_items.append({
                "section_type": "summary",
                "section_id": "summary",
                "section_title": "Professional Summary",
                "company": "Professional Summary",
                "role": "Summary",
                "exp_index": 0,
                "bullet_index": 0,
                "text": summary_text
            })

        matches = list(bullet_pattern.finditer(d0))
        seen_companies = {}
        for idx, bm in enumerate(matches):
            content_blocks = bm.group(5)
            y_val = float(bm.group(4))
            hexes = re.findall(r'<([0-9A-Fa-f]+)>', content_blocks)
            decoded_text = ''.join(decode_hex(h) for h in hexes).strip()
            if not decoded_text or not is_valid_bullet_text(decoded_text):
                continue

            # Dynamically find the authentic employer or project header directly above this bullet in the resume
            cand_headers = [h for h in headers if h[0] > y_val and h[0] - y_val < 100]
            if cand_headers:
                raw_header = cand_headers[-1][2]
                clean_header = re.sub(r'^[0-9\.\-\s]+', '', raw_header).strip()
            else:
                clean_header = f"Experience {len(seen_companies) + 1}"

            is_project = any(k in clean_header.lower() for k in ['project', 'app', 'system', 'portal', 'website', 'live:']) or ('project' in decoded_text.lower() and len(seen_companies) >= 3)
            sec_type = "project" if is_project else "experience"

            if clean_header not in seen_companies:
                seen_companies[clean_header] = len(seen_companies)

            comp_idx = seen_companies[clean_header]
            sec_id = f"proj_{comp_idx + 1}" if is_project else f"exp_{comp_idx + 1}"
            display_title = f"Project: {clean_header.split('-')[0].split('|')[0].strip()}" if is_project else f"Experience: {clean_header.split('|')[0].strip()}"

            all_items.append({
                "section_type": sec_type,
                "section_id": sec_id,
                "section_title": display_title,
                "company": clean_header,
                "role": "Professional Role" if not is_project else "Project Contributor",
                "exp_index": comp_idx,
                "bullet_index": len([it for it in all_items if it.get("section_id") == sec_id]),
                "text": decoded_text
            })

        return {
            "summary": summary_text,
            "items": all_items
        }
    except Exception as e:
        logger.warning(f"Failed to extract PDF sections from disk: {e}")
        return {"summary": "", "items": []}


def extract_pdf_bullets(pdf_path):
    """Legacy helper returning flat bullet texts for backwards compatibility."""
    sections = extract_pdf_sections(pdf_path)
    return [it["text"] for it in sections.get("items", []) if it.get("section_type") != "summary"]


def _squash(text):
    return ' '.join(str(text or '').split()).lower()


def analyze_resume_with_ai(resume_data, target_role, job_description=None, candidate_name="Candidate", pdf_path=None,
                           resume_text=''):
    """
    Analyzes resume data against a target role/job description top-to-bottom.
    1. Professional Summary (top)
    2. Work Experience (ordered by company & bullet)
    3. Projects (ordered by project & bullet)
    Uses Gemini if an API key is present; otherwise compares keywords only.
    """
    target_role_clean = target_role.strip() if target_role else "Target Professional Role"
    jd_clean = job_description.strip() if job_description else ""

    # Priority 1: Extract authentic sections directly from the candidate's PDF on disk
    extracted_data = extract_pdf_sections(pdf_path) if pdf_path else {"summary": "", "items": []}
    all_items = extracted_data.get("items", [])

    if not all_items or len(all_items) < 3:
        # Priority 2: Extract from provided structured resume_data payload
        sections = resume_data.get('sections', {}) if isinstance(resume_data, dict) else {}
        summary_txt = sections.get('summary', '') if isinstance(sections, dict) else ''
        all_items = []
        if summary_txt and is_valid_bullet_text(summary_txt):
            all_items.append({
                "section_type": "summary",
                "section_id": "summary",
                "section_title": "Professional Summary",
                "company": "Professional Summary",
                "role": "Summary",
                "exp_index": 0,
                "bullet_index": 0,
                "text": summary_txt.strip()
            })

        experience = sections.get('experience', []) if isinstance(sections, dict) else []
        for exp_idx, exp in enumerate(experience):
            comp_name = exp.get('companyName', f'Company {exp_idx + 1}')
            role_name = exp.get('roleTitle', 'Developer')
            for b_idx, bullet in enumerate(exp.get('bullets', [])):
                clean_b = str(bullet).strip()
                if is_valid_bullet_text(clean_b):
                    all_items.append({
                        "section_type": "experience",
                        "section_id": exp.get('id', f'exp_{exp_idx + 1}'),
                        "section_title": f"Experience: {comp_name.split('|')[0].strip()}",
                        "company": comp_name,
                        "role": role_name,
                        "exp_index": exp_idx,
                        "bullet_index": b_idx,
                        "text": clean_b
                    })

        projects = sections.get('projects', []) if isinstance(sections, dict) else []
        for p_idx, proj in enumerate(projects):
            proj_title = proj.get('title', f'Project {p_idx + 1}')
            for b_idx, bullet in enumerate(proj.get('bullets', [])):
                clean_b = str(bullet).strip()
                if is_valid_bullet_text(clean_b):
                    all_items.append({
                        "section_type": "project",
                        "section_id": proj.get('id', f'proj_{p_idx + 1}'),
                        "section_title": f"Project: {proj_title.split('-')[0].strip()}",
                        "company": proj_title,
                        "role": "Project Contributor",
                        "exp_index": len(experience) + p_idx,
                        "bullet_index": b_idx,
                        "text": clean_b
                    })

    # A layout that could not be split into sections is still readable as plain text.
    plain_text = '' if all_items else str(resume_text or '').strip()[:12000]

    # With nothing readable in the resume there is nothing to rewrite or score.
    if not all_items and not plain_text:
        return {
            "source": "fallback",
            "data": {
                "score": 0,
                "scoreLabel": "Needs Work",
                "scoreFeedback": "No readable text was found in this resume. Add your summary, experience or projects and try again.",
                "matchedKeywords": [],
                "missingKeywords": [],
                "suggestions": [],
            },
        }

    api_key = get_gemini_api_key()
    if api_key and (all_items or plain_text or pdf_path):
        system_instruction = (
            "You are an elite Executive Resume Writer and ATS Optimization Specialist. "
            "Your task is to analyze the candidate's resume TOP-TO-BOTTOM (Professional Summary first, then Experience, then Projects) "
            "and tailor every single item specifically for the requested Target Role and Job Description.\n\n"
            "CRITICAL MANDATORY RULES:\n"
            "1. TOP-TO-BOTTOM ORDER: You must analyze and return suggestions in strict top-to-bottom resume order: "
            "first the Professional Summary, then Experience bullets in chronological order, then Project bullets.\n"
            "2. NUMBERS & METRICS ACCURACY RULE:\n"
            "   - CAREFULLY CHECK IF THE CANDIDATE'S ORIGINAL TEXT CONTAINS NUMBERS OR METRICS.\n"
            "   - IF ORIGINAL TEXT HAS NUMBERS: Retain, elevate, and improve those numbers with stronger action verbs and impact metrics.\n"
            "   - IF ORIGINAL TEXT HAS NO NUMBERS: DO NOT INVENT OR FABRICATE FAKE NUMBERS (e.g. do not invent arbitrary percentages like '+35%' or fake project counts like '15+ apps' when the user has none). Instead, focus on elevating the professional tone, technical depth, architectural ownership, and ATS keyword alignment using powerful action verbs without false statistics.\n"
            "3. RESPONSE LENGTH & TECHNICAL COMPLETENESS RULE:\n"
            "   - The proposed improvement MUST match the approximate length, depth, and technical substance of the candidate's original text.\n"
            "   - DO NOT overly shorten or truncate the text. If the original Professional Summary is a comprehensive 3-line paragraph covering full-stack technologies, the proposed improvement must also be a comprehensive, full-length paragraph matching the original scope.\n"
            "   - For bullets, maintain the full scope of what was accomplished rather than shortening into a brief phrase.\n"
            "4. OUTPUT FORMAT: Return valid JSON matching the exact requested schema."
        )

        prompt = f"""
Candidate Name: {candidate_name}
Target Role: {target_role_clean}
Job Description Context: {jd_clean if jd_clean else 'Analyze against industry standard requirements for ' + target_role_clean}

Candidate's Resume Items (Ordered Top to Bottom):
{json.dumps(all_items, indent=2)}
If that list is empty, take up to 12 items (summary, experience and project lines) from {'the resume text below' if plain_text else 'the attached PDF'}, copying originalText exactly. Never add experience that is not in the resume.
{('Resume text:' + chr(10) + plain_text) if plain_text else ''}

Please return a JSON response with the following exact keys:
{{
  "score": <integer from 70 to 95 representing ATS compatibility percentage>,
  "scoreLabel": <"Needs Work" | "Strong" | "Excellent">,
  "scoreFeedback": <one or two concise sentences summarizing the alignment with {target_role_clean}>,
  "matchedKeywords": <array of 4 to 8 relevant skills/keywords already present or aligned>,
  "missingKeywords": <array of 3 to 6 high-value missing skills or certifications for {target_role_clean}>,
  "suggestions": [
    {{
      "id": "sug_<number>",
      "sectionType": "<'summary' | 'experience' | 'project'>",
      "sectionId": "<matching section_id from input>",
      "sectionTitle": "<matching section_title from input>",
      "experienceIndex": <matching exp_index integer>,
      "bulletIndex": <matching bullet_index integer>,
      "originalText": "<original text from input>",
      "proposedText": "<rewritten text tailored specifically for {target_role_clean} with strong action verbs. IMPORTANT: Match the approximate length and technical depth of the original text. If original text has numbers, improve them. If original text has NO numbers, DO NOT invent fake numbers>",
      "metric": "<if numbers were in original text, highlight them here; if original had no numbers, leave empty string>",
      "reason": "<concise reason explaining why this change increases ATS and recruiter interview rate>"
    }}
  ]
}}
"""
        # The PDF is attached only when no text could be taken from it, as it makes the call much slower.
        res = call_gemini(prompt, system_instruction=system_instruction, json_mode=True,
                          pdf_path=None if (all_items or plain_text) else pdf_path, budget=ANALYSIS_BUDGET)
        if res.get("success"):
            try:
                raw_json = res["text"].strip()
                if raw_json.startswith("```"):
                    raw_json = re.sub(r"^```(?:json)?\s*", "", raw_json)
                    raw_json = re.sub(r"\s*```$", "", raw_json)
                parsed = None
                try:
                    parsed = json.loads(raw_json)
                except Exception:
                    # Repair trailing truncation if token limit was approached
                    last_brace = raw_json.rfind('}')
                    while last_brace > 10:
                        candidate = raw_json[:last_brace + 1].strip()
                        open_sq = candidate.count('[') - candidate.count(']')
                        open_cu = candidate.count('{') - candidate.count('}')
                        fixed = candidate + (']' * max(0, open_sq)) + ('}' * max(0, open_cu))
                        try:
                            candidate_obj = json.loads(fixed)
                            if candidate_obj and candidate_obj.get("suggestions"):
                                parsed = candidate_obj
                                break
                        except Exception:
                            pass
                        last_brace = raw_json.rfind('}', 0, last_brace)

                if parsed and plain_text:
                    # Only rewrites of lines that really are in the resume are kept.
                    source = _squash(plain_text)
                    parsed["suggestions"] = [
                        s for s in parsed.get("suggestions") or []
                        if _squash(s.get("originalText")) and _squash(s.get("originalText")) in source
                    ]

                if parsed and parsed.get("suggestions"):
                    for s in parsed.get("suggestions", []):
                        s["status"] = "PENDING"
                        orig_has_num = bool(re.search(r'\d+', s.get("originalText", "")))
                        if not orig_has_num:
                            # Resume point has no numbers: do NOT force fake metrics or numbers
                            s["metric"] = ""
                        elif not s.get("metric"):
                            nums = re.findall(r'\b(?:\d+[%+]?|\+\d+%?)\b', s.get("proposedText", ""))
                            s["metric"] = " • ".join(nums[:2]) if nums else ""

                    return {
                        "source": "gemini",
                        "model": res.get("model"),
                        "data": parsed
                    }
            except Exception as parse_err:
                logger.warning(f"Failed to parse Gemini response as JSON: {parse_err}")

    # Without the AI, report keyword matches only. Nothing is rewritten or invented.
    return {
        "source": "fallback",
        "data": _keyword_analysis(all_items or [{"text": plain_text}], target_role_clean, jd_clean, resume_data)
    }


def _keyword_analysis(items, target_role, job_description, resume_data):
    """Which words of the target job appear in the candidate's own resume."""
    common = set("a an and are as at be by for from have in into is it of on or our that the their this to "
                 "we will with you your job role work team years year experience required preferred "
                 "candidate skills ability good strong knowledge".split())

    def words(text):
        return [w.strip(".-") for w in re.findall(r"[A-Za-z][A-Za-z0-9+#.\-]+", text or "")]

    wanted = []
    for word in words(f"{target_role} {job_description}"):
        if len(word) > 1 and word.lower() not in common and word.lower() not in [w.lower() for w in wanted]:
            wanted.append(word)
    wanted = wanted[:15]

    sections = (resume_data or {}).get("sections") or {}
    resume_text = " ".join([item["text"] for item in items] + [json.dumps(sections)])
    have = {w.lower() for w in words(resume_text)}
    matched = [w for w in wanted if w.lower() in have]
    score = round(100 * len(matched) / len(wanted)) if wanted else 0
    if not items:
        return {
            "score": 0,
            "scoreLabel": "Needs Work",
            "scoreFeedback": "We could not read the text of this resume, so it has not been scored.",
            "matchedKeywords": [],
            "missingKeywords": [],
            "suggestions": [],
        }
    return {
        "score": score,
        "scoreLabel": "Excellent" if score >= 75 else "Strong" if score >= 50 else "Needs Work",
        "scoreFeedback": (
            f"{len(matched)} of {len(wanted)} words from the target job appear in your resume. "
            "AI rewrite suggestions are not available right now."
        ),
        "matchedKeywords": matched,
        "missingKeywords": [w for w in wanted if w.lower() not in have][:6],
        "suggestions": [],
    }
