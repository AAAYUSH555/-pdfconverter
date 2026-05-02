import os
import re
import fitz  # PyMuPDF
from groq import Groq
from flask import Flask, request, jsonify, send_file, render_template
from fpdf import FPDF
from dotenv import load_dotenv
import traceback

load_dotenv()

app = Flask(__name__)
app.config['UPLOAD_FOLDER'] = 'uploads'
os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)

# ==========================================
# Groq API Configuration
# ==========================================
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
GROQ_MODEL = "llama-3.3-70b-versatile"

if GROQ_API_KEY and GROQ_API_KEY != "YOUR_GROQ_KEY_HERE":
    groq_client = Groq(api_key=GROQ_API_KEY)
else:
    groq_client = None
# ==========================================

# Keywords in font names that indicate Legacy or Unicode Hindi fonts
HINDI_FONT_KEYWORDS = [
    "kruti", "dev", "devlys", "mangal", "chanakya", "shusha", "akruti", 
    "hindi", "lipi", "agra", "kokila", "aparajita", "utsah",
    "krishna", "yogesh", "kundli", "abbasi", "bhaskar", "shree", "kanak",
    "ambika", "shivaji", "dv-"
]

# Standard Devanagari Unicode range
HINDI_UNICODE_REGEX = re.compile(r'[\u0900-\u097F]')

def is_hindi_font_name(font_name):
    fn = font_name.lower()
    # Exclude false positives from standard PDF/System names
    if "device" in fn or "dejavu" in fn or "standard" in fn:
        return False
    return any(kw in fn for kw in HINDI_FONT_KEYWORDS)

def looks_like_garbled_legacy(text):
    """Heuristic to detect garbled ASCII produced by legacy Hindi fonts."""
    if not text.strip():
        return False
    # Common legacy markers: characters like ~ { } | \ ^ [ ] are used for matras/half-chars
    legacy_markers = "~{}|\\^[]"
    marker_count = sum(1 for c in text if c in legacy_markers)
    
    # If it has multiple markers, it's almost certainly legacy Hindi
    if marker_count >= 2:
        return True
    # If it has one marker and is short, likely legacy
    if marker_count >= 1 and len(text) < 15:
        return True
    
    # Check for character distribution that is unlikely in English
    # e.g. very frequent lowercase vowels with weird punctuation
    # This is a bit risky, so we'll stick to markers for now.
    return False

def clean_extracted_line(line):
    if not line.strip():
        return ""
    
    # 1. Start/End of line slashes (minimal)
    line = re.sub(r'^\s*/\s*', '', line)
    line = re.sub(r'\s*/\s*$', '', line)
    # 2. Around brackets/options labels - be careful not to remove content
    line = re.sub(r'[\s/]*([\(\[][a-zA-Z0-9][\)\]])[\s/]*', r' \1 ', line).strip()
    # 3. Around question numbers
    line = re.sub(r'[\s/]*(\d+[\.\)])[\s/]*', r'\1 ', line).strip()
    # 4. Between content (loose slashes) - only remove isolated slashes
    line = re.sub(r'\s+/\s+', ' ', line)
    # 5. Collapse multiple spaces
    line = re.sub(r'\s+', ' ', line).strip()
    
    # Don't aggressively filter - only remove if it's obviously noise
    # A line with at least one alphanumeric character should be kept
    alnum_count = sum(1 for c in line if c.isalnum())
    if alnum_count == 0:
        return ""
            
    return line


@app.errorhandler(Exception)
def handle_exception(e):
    # Pass through HTTP errors
    if hasattr(e, 'code') and e.code < 500:
        return jsonify({"error": str(e)}), e.code
    
    # Capture the full traceback
    tb = traceback.format_exc()
    print(f"CRITICAL ERROR:\n{tb}")
    
    return jsonify({
        "error": "Internal Server Error",
        "details": str(e),
        "traceback": tb
    }), 500


@app.route('/')
def index():
    return render_template('index.html')

@app.route('/health')
def health():
    return jsonify({"status": "healthy"}), 200

@app.route('/upload', methods=['POST'])
def upload_file():
    if 'file' not in request.files:
        return jsonify({"error": "No file part"}), 400
    file = request.files['file']
    if file.filename == '':
        return jsonify({"error": "No selected file"}), 400
    
    try:
        filepath = os.path.join(app.config['UPLOAD_FOLDER'], file.filename)
        file.save(filepath)
        
        doc = fitz.open(filepath)
        extracted_english_lines = []
        
        for page in doc:
            # Grouping by lines manually for better control
            blocks = page.get_text("dict")["blocks"]
            spans_on_page = []
            for b in blocks:
                if "lines" in b:
                    for line in b["lines"]:
                        for span in line["spans"]:
                            spans_on_page.append(span)
            
            # Sort spans by vertical position (Y), then horizontal (X)
            spans_on_page.sort(key=lambda x: (round(x["bbox"][1]), x["bbox"][0]))
            
            # Split into columns (assuming standard A4 / center split around 297)
            left_spans = [s for s in spans_on_page if s["bbox"][0] < 297]
            right_spans = [s for s in spans_on_page if s["bbox"][0] >= 297]
            
            # Sort each column individually (Reading order: Top to Bottom)
            left_spans.sort(key=lambda x: (round(x["bbox"][1]), x["bbox"][0]))
            right_spans.sort(key=lambda x: (round(x["bbox"][1]), x["bbox"][0]))
            
            # Sequence the extraction: Left column first, then Right column
            for spans_subset in [left_spans, right_spans]:
                current_line_y = -1
                current_line_text = ""
                for span in spans_subset:
                    if abs(span["bbox"][1] - current_line_y) > 2: # New line detected
                        if current_line_text.strip():
                            cleaned = clean_extracted_line(current_line_text)
                            if cleaned and (not extracted_english_lines or cleaned != extracted_english_lines[-1]):
                                extracted_english_lines.append(cleaned)
                        current_line_y = span["bbox"][1]
                        current_line_text = ""
                    
                    # Clean text of common noise
                    text = span["text"].strip()
                    if not text or text == "/":
                        continue
                    
                    # Check for option labels and common English words
                    contains_option = bool(re.search(r'[\(\[]?[a-dA-D0-9][\.\)\]।]', text))
                    # Also check if this is a standalone option letter (a, b, c, d) or digit that follows an opening paren
                    is_option_letter = bool(re.match(r'^[a-dA-D0-9]$', text)) and (
                        current_line_text.endswith('(') or current_line_text.endswith('[')
                    )
                    # Extended list of common English words including days, months, and exam terms
                    common_eng = any(w in text.lower() for w in ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec", 
                                                                  "thursday", "monday", "tuesday", "wednesday", "friday", "saturday", "sunday",
                                                                  "day", "date", "year", "question", "answer", "option", "the", "and", "but",
                                                                  "reasoning", "ssc", "cgl", "chsl", "rrb", "alp", "police", "bank", "clerk"])

                    # Filter Hindi/Legacy fonts as before, BUT always keep options or common English
                    if contains_option or is_option_letter or common_eng:
                         if current_line_text.endswith('(') or text.startswith(')') or text.startswith('.'):
                             current_line_text += text
                         else:
                             current_line_text += " " + text
                    elif not is_hindi_font_name(span["font"]) and not bool(HINDI_UNICODE_REGEX.search(span["text"])):
                        # Don't filter garbled_legacy check - keep all non-Hindi content
                        if current_line_text.endswith('(') or text.startswith(')') or text.startswith('.'):
                            current_line_text += text
                        else:
                            current_line_text += " " + text

                if current_line_text.strip():
                    cleaned = clean_extracted_line(current_line_text)
                    # Less strict deduplication - allow consecutive identical lines if they contain options
                    if cleaned:
                        is_option = bool(re.search(r'[\(\[]?[a-dA-D][\.\)\]]', cleaned))
                        if is_option or not extracted_english_lines or cleaned != extracted_english_lines[-1]:
                            extracted_english_lines.append(cleaned)
        
        doc.close()
        
        full_text = "\n".join(extracted_english_lines)
        return jsonify({"english_text": full_text})
        
    except Exception as e:
        print(f"PDF Extraction Error: {str(e)}")
        return jsonify({"error": f"PDF Extraction Error: {str(e)}"}), 500

def translate_with_groq(text):
    """Fallback translation using Groq (Llama 3)."""
    if not groq_client:
        return None
        
    prompt = (
        "Translate this English exam/document into professional Bengali. "
        "IMPORTANT RULES:\n"
        "1. Strictly maintain the structure of questions and options.\n"
        "2. Keep ALL option letters (a, b, c, d) and question numbers (e.g., 1., 2., 3.) identical to the source.\n"
        "3. Output ONLY the translated text, no conversational filler or intro/outro.\n"
        "4. DO NOT omit any text. Every sentence must be translated.\n"
        "5. Standard format:\n"
        "   Number. Question Text\n"
        "   (a) Option text (b) Option text\n"
        "   (c) Option text (d) Option text\n\n"
        f"Text to translate:\n{text}"
    )
    
    try:
        chat_completion = groq_client.chat.completions.create(
            messages=[
                {"role": "system", "content": "You are a professional translator specializing in English to Bengali."},
                {"role": "user", "content": prompt}
            ],
            model=GROQ_MODEL,
        )
        return chat_completion.choices[0].message.content
    except Exception as e:
        print(f"Groq API Error: {str(e)}")
        return None

@app.route('/translate', methods=['POST'])
def translate_text():
    if groq_client is None:
        return jsonify({"error": "Groq API not initialized. Check your GROQ_API_KEY in environment variables."}), 400
        
    data = request.json
    text = data.get("text")
    
    if not text:
        return jsonify({"error": "No text provided"}), 400
    
    # Split text into chunks of ~5,000 characters to ensure the AI has enough space to complete the translation without truncation
    chunk_size = 5000
    chunks = [text[i:i+chunk_size] for i in range(0, len(text), chunk_size)]
    
    translated_chunks = []
    try:
        for chunk in chunks:
            translated_text = translate_with_groq(chunk)
            
            if translated_text:
                translated_chunks.append(translated_text)
            else:
                raise Exception("Groq translation failed for this chunk.")
            
        return jsonify({"bengali_text": "\n\n".join(translated_chunks)})
    except Exception as e:
        print(f"AI Translation Error: {str(e)}")
        return jsonify({"error": f"AI Translation Error: {str(e)}"}), 500
def sanitize_for_pdf(text):
    """Remove or replace Unicode characters that helvetica font can't encode."""
    # Replace smart quotes and other special Unicode characters
    replacements = {
        '\u2019': "'",   # Right single quotation mark
        '\u2018': "'",   # Left single quotation mark
        '\u201D': '"',   # Right double quotation mark
        '\u201C': '"',   # Left double quotation mark
        '\u2013': '-',   # En dash
        '\u2014': '-',   # Em dash
        '\u2010': '-',   # Hyphen
        '\u00A0': ' ',   # Non-breaking space
        '\u2026': '...',  # Ellipsis
    }
    for old, new in replacements.items():
        text = text.replace(old, new)
    
    # Ensure all text is properly encoded
    try:
        # Try to encode as latin-1 (what Helvetica supports)
        text.encode('latin-1')
    except UnicodeEncodeError:
        # If there are problematic characters, try to remove them gracefully
        text = text.encode('latin-1', errors='replace').decode('latin-1')
    
    return text
def get_question_blocks(text):
    """Splits text into chunks starting with a question number (e.g., '1.', '2.', '১।')."""
    # Regex to find numbers (English or Bengali) followed by a dot, bracket, or daari,
    # at the start of a line (ignoring leading whitespace/markdown)
    blocks = re.split(r'(?m)^\s*(?:\*\*|__)?(\d+[.)।].*)', text)
    
    result = []
    # Re-assemble blocks
    if blocks and blocks[0].strip():
        result.append(blocks[0].strip())
        
    for i in range(1, len(blocks), 2):
        q_head = blocks[i]
        q_body = blocks[i+1] if i+1 < len(blocks) else ""
        result.append((q_head + q_body).strip())
    
    return result

@app.route('/generate_pdf', methods=['POST'])
def generate_pdf():
    data = request.json
    english_text = data.get("english_text", "")
    bengali_text = data.get("bengali_text", "")
    layout = data.get("layout", "side-by-side")
    
    pdf = FPDF()
    pdf.set_auto_page_break(auto=True, margin=12)
    
    font_path = os.path.join("fonts", "NotoSansBengali-Regular.ttf")
    has_font = os.path.exists(font_path)
    
    if layout == "side-by-side":
        # Side-by-side bilingual layout
        pdf.add_page()
        margin = 10
        col_width = (pdf.w - (margin * 2) - 3) / 2  # Two columns with gap
        line_height = 4.5
        
        # Title
        pdf.set_xy(margin, margin)
        pdf.set_font("helvetica", "B", 11)
        pdf.cell(pdf.w - (margin * 2), 7, "English - Bengali Translation", ln=True, align='C')
        pdf.ln(2)
        
        # Split texts into lines, preserving empty lines for structure
        english_lines = english_text.split('\n')
        bengali_lines = bengali_text.split('\n')
        
        # Pad shorter list with empty strings
        max_lines = max(len(english_lines), len(bengali_lines))
        english_lines.extend([''] * (max_lines - len(english_lines)))
        bengali_lines.extend([''] * (max_lines - len(bengali_lines)))
        
        # Add Bengali font if available
        if has_font:
            pdf.add_font("Bengali", "", font_path)
        
        # Render line by line
        current_y = pdf.get_y()
        for i in range(max_lines):
            # Check page break (leave 20mm at bottom)
            if current_y > pdf.h - 20:
                pdf.add_page()
                current_y = 12
            
            eng_line = english_lines[i].strip() if i < len(english_lines) else ""
            ben_line = bengali_lines[i].strip() if i < len(bengali_lines) else ""
            
            # Add spacing before question numbers
            is_question_start = eng_line and re.match(r'^\d+[\.\)।]', eng_line)
            if is_question_start and i > 0:
                current_y += 1.5
            
            # English column
            pdf.set_xy(margin, current_y)
            pdf.set_font("helvetica", size=9)
            sanitized_eng = sanitize_for_pdf(eng_line) if eng_line else ""
            
            # Calculate height for English text
            eng_height = pdf.get_string_width(sanitized_eng) / col_width
            if eng_height < 1:
                eng_height = line_height
            else:
                eng_height = (int(eng_height / line_height) + 1) * line_height
            
            # Draw English text
            pdf.multi_cell(col_width, line_height, txt=sanitized_eng, border=0, align='L')
            
            # Bengali column at same Y
            pdf.set_xy(margin + col_width + 3, current_y)
            if has_font:
                pdf.set_font("Bengali", size=10)
            else:
                pdf.set_font("helvetica", size=9)
            
            ben_text = ben_line if ben_line else ""
            ben_height = pdf.get_string_width(ben_text) / col_width
            if ben_height < 1:
                ben_height = line_height
            else:
                ben_height = (int(ben_height / line_height) + 1) * line_height
            
            # Draw Bengali text
            pdf.multi_cell(col_width, line_height, txt=ben_text, border=0, align='L')
            
            # Move Y to the next line based on the taller column
            max_height = max(eng_height, ben_height)
            current_y += max_height
    else:
        # Standard layout: Bengali first, then English
        # PAGE 1: BENGALI
        pdf.add_page()
        if has_font:
            pdf.add_font("Bengali", "", font_path)
            pdf.set_font("Bengali", "B", 14)
            pdf.cell(0, 10, "অনূদিত বাংলা টেক্সট", ln=True, align='C')
            pdf.ln(4)
            pdf.set_font("Bengali", size=11)
        else:
            pdf.set_font("helvetica", "B", 14)
            pdf.cell(0, 10, "Bengali Translation", ln=True, align='C')
            pdf.ln(4)
            pdf.set_font("helvetica", size=10)
        
        # Add spacing between questions in Bengali
        bengali_para_lines = bengali_text.split('\n')
        for line in bengali_para_lines:
            if line.strip():
                pdf.multi_cell(0, 5, txt=line.strip())
                # Add extra space after question numbers
                if re.match(r'^\d+[\.\)।]', line.strip()):
                    pdf.ln(1)
        
        # PAGE 2: ENGLISH
        pdf.add_page()
        pdf.set_font("helvetica", "B", 14)
        pdf.cell(0, 10, "Extracted English Text", ln=True, align='C')
        pdf.ln(4)
        pdf.set_font("helvetica", size=10)
        
        # Add spacing between questions in English
        english_para_lines = english_text.split('\n')
        for line in english_para_lines:
            if line.strip():
                english_safe = sanitize_for_pdf(line.strip())
                pdf.multi_cell(0, 5, txt=english_safe)
                # Add extra space after question numbers
                if re.match(r'^\d+[\.\)।]', line.strip()):
                    pdf.ln(1)
    
    import uuid
    output_name = f"translated_result_{uuid.uuid4().hex[:6]}.pdf"
    output_path = os.path.join(app.config['UPLOAD_FOLDER'], output_name)
    pdf.output(output_path)
    
    is_preview = data.get("preview", False)
    if is_preview:
        return send_file(output_path, mimetype='application/pdf')
    else:
        return send_file(output_path, as_attachment=True, download_name=output_name)

if __name__ == '__main__':
    app.run(debug=True, port=5000)
