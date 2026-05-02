import os
import re
import fitz  # PyMuPDF
from groq import Groq
from flask import Flask, request, jsonify, send_file, render_template
from fpdf import FPDF
from fpdf.enums import MethodReturnValue, WrapMode, XPos, YPos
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
def normalize_pdf_text(text):
    """Normalize common punctuation while preserving Bengali/Unicode text."""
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
    return text


def sanitize_for_pdf(text):
    """Backward-compatible wrapper that no longer destroys Bengali text."""
    return normalize_pdf_text(text)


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


def measure_multicell_height(pdf, width, line_height, text, font_family, font_size):
    """Measure wrapped text height without writing it to the page."""
    if not text:
        return line_height

    pdf.set_font(font_family, size=font_size)
    return pdf.multi_cell(
        width,
        line_height,
        text=text,
        dry_run=True,
        output=MethodReturnValue.HEIGHT,
        wrapmode=WrapMode.CHAR,
    )


def write_wrapped_text(pdf, x, y, width, line_height, text, font_family, font_size):
    pdf.set_xy(x, y)
    pdf.set_font(font_family, size=font_size)
    pdf.multi_cell(
        width,
        line_height,
        text=text,
        border=0,
        align='L',
        new_x=XPos.LEFT,
        new_y=YPos.NEXT,
        wrapmode=WrapMode.CHAR,
    )


def render_side_by_side_pdf(pdf, english_text, bengali_text, english_font, bengali_font):
    margin = 10
    gutter = 4
    line_height = 4.8
    col_width = (pdf.w - (margin * 2) - gutter) / 2
    page_bottom = pdf.h - 12
    current_y = pdf.get_y()

    english_blocks = get_question_blocks(english_text) or [english_text]
    bengali_blocks = get_question_blocks(bengali_text) or [bengali_text]
    max_blocks = max(len(english_blocks), len(bengali_blocks))
    english_blocks.extend([''] * (max_blocks - len(english_blocks)))
    bengali_blocks.extend([''] * (max_blocks - len(bengali_blocks)))

    for eng_block, ben_block in zip(english_blocks, bengali_blocks):
        eng_block = eng_block.strip()
        ben_block = ben_block.strip()
        eng_height = measure_multicell_height(pdf, col_width, line_height, eng_block, english_font, 9)
        ben_height = measure_multicell_height(pdf, col_width, line_height, ben_block, bengali_font, 9)
        row_height = max(eng_height, ben_height, line_height) + 3

        if current_y + row_height > page_bottom:
            pdf.add_page()
            current_y = margin

        write_wrapped_text(pdf, margin, current_y, col_width, line_height, eng_block, english_font, 9)
        write_wrapped_text(pdf, margin + col_width + gutter, current_y, col_width, line_height, ben_block, bengali_font, 9)

        current_y += row_height


def render_standard_pdf(pdf, english_text, bengali_text, english_font, bengali_font):
    margin = 10
    width = pdf.w - (margin * 2)
    line_height = 5

    pdf.set_font(bengali_font, "B" if bengali_font == "helvetica" else "", 12)
    pdf.cell(0, 8, "Bengali Translation", ln=True)
    write_wrapped_text(pdf, margin, pdf.get_y(), width, line_height, bengali_text, bengali_font, 10)

    pdf.add_page()
    pdf.set_font(english_font, "B" if english_font == "helvetica" else "", 12)
    pdf.cell(0, 8, "English Reference", ln=True)
    write_wrapped_text(pdf, margin, pdf.get_y(), width, line_height, english_text, english_font, 10)


def find_latin_fallback_font():
    """Find a local TrueType font for Latin text inside Bengali runs."""
    candidates = [
        os.path.join("fonts", "NotoSans-Regular.ttf"),
        os.path.join("fonts", "DejaVuSans.ttf"),
        r"C:\Windows\Fonts\arial.ttf",
        r"C:\Windows\Fonts\calibri.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    ]
    for candidate in candidates:
        if os.path.exists(candidate):
            return candidate
    return None

@app.route('/generate_pdf', methods=['POST'])
def generate_pdf():
    data = request.json
    english_text = data.get("english_text", "")
    bengali_text = data.get("bengali_text", "")
    layout = data.get("layout", "side-by-side")
    
    # Normalize punctuation, but preserve Unicode Bengali characters.
    english_text = normalize_pdf_text(english_text)
    bengali_text = normalize_pdf_text(bengali_text)
    
    pdf = FPDF()
    pdf.set_auto_page_break(auto=True, margin=10)
    pdf.add_page()
    
    font_path = os.path.join("fonts", "NotoSansBengali-Regular.ttf")
    has_font = os.path.exists(font_path)
    if not has_font:
        return jsonify({"error": "Bengali font missing: fonts/NotoSansBengali-Regular.ttf"}), 500
    
    pdf.add_font("Bengali", "", font_path)
    latin_fallback_path = find_latin_fallback_font()
    if latin_fallback_path:
        pdf.add_font("LatinFallback", "", latin_fallback_path)
        pdf.set_fallback_fonts(["LatinFallback"])

    english_font = "helvetica"
    bengali_font = "Bengali"
    
    # Title
    pdf.set_font("helvetica", "B", 14)
    pdf.cell(0, 8, "English - Bengali Translation", ln=True, align='C')
    pdf.ln(4)

    if layout == "standard":
        render_standard_pdf(pdf, english_text, bengali_text, english_font, bengali_font)
    else:
        render_side_by_side_pdf(pdf, english_text, bengali_text, english_font, bengali_font)
    
    output_path = os.path.join(app.config['UPLOAD_FOLDER'], "translated_result.pdf")
    pdf.output(output_path)
    
    return send_file(output_path, as_attachment=True)

if __name__ == '__main__':
    app.run(debug=True, port=5000)
