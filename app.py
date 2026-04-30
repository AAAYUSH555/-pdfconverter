import os
import re
import fitz  # PyMuPDF
import google.generativeai as genai
from groq import Groq
from flask import Flask, request, jsonify, send_file, render_template
from fpdf import FPDF
from dotenv import load_dotenv
import time
import traceback

load_dotenv()

app = Flask(__name__)
app.config['UPLOAD_FOLDER'] = 'uploads'
os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)

# ==========================================
# Gemini API Configuration
# THE API KEY IS NOW LOADED FROM THE .env FILE
# ==========================================
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
# ==========================================

# Use 'gemini-2.0-flash' which is verified to be available in your account (as of 2026).
MODEL_NAME = "gemini-2.0-flash"

if GEMINI_API_KEY and GEMINI_API_KEY != "YOUR_API_KEY_HERE":
    print("Gemini API Key detected.")
    genai.configure(api_key=GEMINI_API_KEY)
    model = genai.GenerativeModel(MODEL_NAME)
else:
    print("WARNING: Gemini API Key is MISSING or default.")
    model = None

# ==========================================
# Groq API Configuration (Backup Engine)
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
    
    # 1. Start/End of line slashes
    line = re.sub(r'^\s*/\s*', '', line)
    line = re.sub(r'\s*/\s*$', '', line)
    # 2. Around brackets/options labels - aggressively remove slashes adjacent to them
    line = re.sub(r'[\s/]*([\(\[][a-zA-Z0-9][\)\]])[\s/]*', r' \1 ', line).strip()
    # 3. Around question numbers
    line = re.sub(r'[\s/]*(\d+\.)[\s/]*', r' \1 ', line).strip()
    # 4. Between content (loose slashes)
    line = re.sub(r'\s+/\s*', ' ', line)
    # 5. Collapse multiple spaces
    line = re.sub(r'\s+', ' ', line).strip()
    
    # Backup lenient filter: only discard if it's purely noise
    alnum_count = sum(1 for c in line if c.isalnum())
    if len(line) > 2 and alnum_count / len(line) < 0.2:
        # If it doesn't contain an option label, it's likely noise
        if not bool(re.search(r'[\(\[]?[a-dA-D0-9][\.\)\]]', line)):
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


@app.route('/test_ai')
def test_ai():
    if model is None:
        return jsonify({"error": "Gemini not initialized"}), 400
    try:
        response = model.generate_content("Say 'Gemini is working'")
        return jsonify({"result": response.text})
    except Exception as e:
        return jsonify({"error": str(e), "traceback": traceback.format_exc()}), 500


@app.route('/')
def index():
    return render_template('index.html')

@app.route('/health')
def health():
    return jsonify({"status": "healthy"}), 200

@app.route('/install_deps', methods=['POST'])
def install_deps():
    # On Render/Cloud, dependencies are pre-installed via requirements.txt
    # We return a success message to satisfy the frontend button
    return jsonify({
        "message": "Cloud Environment Detected: Dependencies are pre-managed by the host. No action required.",
        "log": "Dependencies are verified via requirements.txt during deployment."
    }), 200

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
                    
                    # PORTED FROM BACKUP: Check for option labels and common English words
                    contains_option = bool(re.search(r'[\(\[]?[a-dA-D0-9][\.\)\]]', text))
                    common_eng = any(w in text.lower() for w in ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec", "thursday", "monday", "tuesday", "wednesday", "friday", "saturday", "sunday"])

                    # Filter Hindi/Legacy fonts as before, BUT always keep options or common English
                    if contains_option or common_eng:
                         if current_line_text.endswith('(') or text.startswith(')') or text.startswith('.'):
                             current_line_text += text
                         else:
                             current_line_text += " " + text
                    elif not is_hindi_font_name(span["font"]) and not bool(HINDI_UNICODE_REGEX.search(span["text"])) and not looks_like_garbled_legacy(span["text"]):
                        if current_line_text.endswith('(') or text.startswith(')') or text.startswith('.'):
                            current_line_text += text
                        else:
                            current_line_text += " " + text

                if current_line_text.strip():
                    cleaned = clean_extracted_line(current_line_text)
                    if cleaned and (not extracted_english_lines or cleaned != extracted_english_lines[-1]):
                        extracted_english_lines.append(cleaned)
        
        doc.close()
        
        full_text = "\n".join(extracted_english_lines)
        return jsonify({"english_text": full_text})
        
    except Exception as e:
        print(f"PDF Extraction Error: {str(e)}")
        return jsonify({"error": f"PDF Extraction Error: {str(e)}"}), 500

def translate_with_retry(text, retries=3, delay=5):
    """Translates text with a simple exponential backoff for 429 errors."""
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
    
    for i in range(retries):
        try:
            response = model.generate_content(prompt)
            if not response or not hasattr(response, 'text'):
                # Handle potential safety filter blocks
                return "Error: Translation was blocked by AI safety filters or returned empty."
            return response.text
        except Exception as e:
            if "429" in str(e) and i < retries - 1:
                print(f"Rate limit hit. Retrying in {delay}s...")
                time.sleep(delay)
                delay *= 2  # Exponential backoff
            else:
                raise e
    return None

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
    if model is None:
        return jsonify({"error": "AI Engine (Gemini) not initialized. Check your API keys in the host environment variables."}), 400
        
    data = request.json
    text = data.get("text")
    engine = data.get("engine", "auto") # Default to auto fallback
    
    if not text:
        return jsonify({"error": "No text provided"}), 400
    
    # Split text into chunks of ~5,000 characters to ensure the AI has enough space to complete the translation without truncation
    chunk_size = 5000
    chunks = [text[i:i+chunk_size] for i in range(0, len(text), chunk_size)]
    
    translated_chunks = []
    try:
        for chunk in chunks:
            translated_text = None
            
            # --- AI Selection Logic ---
            if engine == "gemini":
                translated_text = translate_with_retry(chunk)
            elif engine == "groq":
                translated_text = translate_with_groq(chunk)
            else: # "auto" fallback mode
                try:
                    translated_text = translate_with_retry(chunk)
                except Exception as gemini_err:
                    print(f"Gemini failed: {str(gemini_err)}. Attempting Groq fallback...")
                
                if not translated_text and groq_client:
                    translated_text = translate_with_groq(chunk)
            
            if translated_text:
                translated_chunks.append(translated_text)
            else:
                raise Exception(f"The selected engine ({engine}) failed to translate this chunk.")
            
        return jsonify({"bengali_text": "\n\n".join(translated_chunks)})
    except Exception as e:
        print(f"AI Translation Error: {str(e)}")
        return jsonify({"error": f"AI Translation Error: {str(e)}"}), 500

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
    layout = data.get("layout", "side-by-side") # default to side-by-side
    
    pdf = FPDF()
    pdf.set_auto_page_break(auto=True, margin=15)
    
    # Load Fonts
    font_path = os.path.join("fonts", "NotoSansBengali-Regular.ttf")
    has_font = os.path.exists(font_path)
    if has_font:
        pdf.add_font("Bengali", "", font_path)

    if layout == "side-by-side":
        # Block-based Pairing (Ensures perfect vertical alignment)
        eng_blocks = get_question_blocks(english_text)
        ben_blocks = get_question_blocks(bengali_text)
        
        pdf.add_page()
        pdf.set_font("helvetica", "B", 14)
        pdf.cell(90, 8, "English Text", border='B', align='L')
        pdf.set_x(110)
        if has_font: pdf.set_font("Bengali", size=14)
        pdf.cell(90, 8, "অনূদিত বাংলা", border='B', align='L')
        pdf.ln(12)
        
        def get_text_height(text, font_family, font_size, width, line_height):
            pdf.set_font(font_family, size=font_size)
            lines = 0
            for paragraph in text.split('\n'):
                if not paragraph:
                    lines += 1
                    continue
                words = paragraph.split(' ')
                current_width = 0
                for word in words:
                    word_width = pdf.get_string_width(word + ' ')
                    if current_width + word_width > width:
                        lines += 1
                        current_width = word_width
                    else:
                        current_width += word_width
                lines += 1
            return lines * line_height

        def map_blocks_by_number(blocks):
            bengali_to_english = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")
            mapping = {}
            unmatched = []
            
            for b in blocks:
                match = re.search(r'^\s*(?:\*\*|__)?(\d+)[.)।]', b)
                if match:
                    num_str = match.group(1).translate(bengali_to_english)
                    mapping[int(num_str)] = b
                elif b.strip():
                    unmatched.append(b)
            return mapping, unmatched

        eng_map, eng_unmatched = map_blocks_by_number(eng_blocks)
        ben_map, ben_unmatched = map_blocks_by_number(ben_blocks)
        
        all_nums = sorted(list(set(eng_map.keys()) | set(ben_map.keys())))
        
        paired_blocks = []
        
        # Add unmatched headers first
        max_unmatched = max(len(eng_unmatched), len(ben_unmatched))
        for i in range(max_unmatched):
            e_text = eng_unmatched[i] if i < len(eng_unmatched) else ""
            b_text = ben_unmatched[i] if i < len(ben_unmatched) else ""
            paired_blocks.append((e_text, b_text))
            
        for num in all_nums:
            e_text = eng_map.get(num, "")
            b_text = ben_map.get(num, "")
            paired_blocks.append((e_text, b_text))

        for eng, ben in paired_blocks:
            
            # Clean English text for latin-1 core font BEFORE measuring and printing
            # This prevents UnicodeEncodeError for smart quotes like '\u2019'
            eng_clean = eng.encode('latin-1', 'ignore').decode('latin-1')
            
            # Estimate block height to avoid splitting columns over a page break
            eng_h = get_text_height(eng_clean, "helvetica", 10, 90, 7)
            ben_h = get_text_height(ben, "Bengali", 10, 95, 7) if has_font else 0
            max_h = max(eng_h, ben_h) + 15  # Added safety margin to prevent bottom edge spillover
            
            y_start = pdf.get_y()
            # If the block won't fit on this page, move to next
            if y_start + max_h > 275:
                pdf.add_page()
                y_start = pdf.get_y()
            
            # Temporarily disable auto page break so set_xy doesn't misbehave
            pdf.set_auto_page_break(auto=False)
            
            # Print English (Left)
            pdf.set_font("helvetica", size=10)
            pdf.set_xy(10, y_start)
            pdf.multi_cell(90, 7, text=eng_clean)
            y_eng = pdf.get_y()
            
            # Print Bengali (Right)
            if has_font:
                pdf.set_font("Bengali", size=10)
                pdf.set_xy(105, y_start)
                pdf.multi_cell(95, 7, text=ben)
                y_ben = pdf.get_y()
            else:
                y_ben = y_start
            
            pdf.set_auto_page_break(auto=True, margin=15)
            # Reset to the bottom of the tallest column before the next block
            pdf.set_y(max(y_eng, y_ben) + 8)

    else: # Default/Standard layout
        # PAGE 1: BENGALI (Lead with Bengali as requested)
        pdf.add_page()
        if has_font:
            pdf.set_font("helvetica", "B", 16)
            pdf.cell(0, 10, "Translated Bengali Text", ln=True, align='C')
            pdf.ln(10)
            pdf.set_font("Bengali", size=12)
            pdf.multi_cell(0, 10, txt=bengali_text)
        else:
            pdf.cell(0, 10, "Font Missing", ln=True)

        # PAGE 2: ENGLISH (Move to reference)
        pdf.add_page()
        pdf.set_font("helvetica", "B", 16)
        pdf.cell(0, 10, "Original English Reference", ln=True, align='C')
        pdf.ln(10)
        pdf.set_font("helvetica", size=11)
        pdf.multi_cell(0, 8, txt=english_text.encode('latin-1', 'ignore').decode('latin-1'))
    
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
