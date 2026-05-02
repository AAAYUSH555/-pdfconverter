import os
import re
import fitz  # PyMuPDF
from groq import Groq
from flask import Flask, request, jsonify, send_file, render_template
from fpdf import FPDF
from dotenv import load_dotenv

load_dotenv()

app = Flask(__name__)
app.config['UPLOAD_FOLDER'] = 'uploads'
os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)

# ==========================================
# Groq API Configuration
# THE API KEY IS NOW LOADED FROM THE .env FILE
# ==========================================
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
GROQ_MODEL = "llama-3.3-70b-versatile"

if GROQ_API_KEY and GROQ_API_KEY != "YOUR_GROQ_KEY_HERE":
    groq_client = Groq(api_key=GROQ_API_KEY)
else:
    groq_client = None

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

@app.route('/')
def index():
    return render_template('index.html')

@app.route('/upload', methods=['POST'])
def upload_file():
    if 'file' not in request.files:
        return jsonify({"error": "No file part"}), 400
    file = request.files['file']
    if file.filename == '':
        return jsonify({"error": "No selected file"}), 400
    
    filepath = os.path.join(app.config['UPLOAD_FOLDER'], file.filename)
    file.save(filepath)
    
    try:
        doc = fitz.open(filepath)
        extracted_english_lines = []
        
        for page in doc:
            # get_text("dict") provides font information
            blocks = page.get_text("dict")["blocks"]
            for b in blocks:
                if "lines" in b:
                    for line in b["lines"]:
                        line_text = ""
                        for span in line["spans"]:
                            font_name = span["font"]
                            text = span["text"]
                            
                            # CHECK 1: Is it a Hindi font or contains Hindi characters?
                            is_hindi_font = is_hindi_font_name(font_name)
                            has_hindi_unicode = bool(HINDI_UNICODE_REGEX.search(text))
                            is_garbled = looks_like_garbled_legacy(text)
                            
                            # NEW: Check if the span contains an option label (e.g. "(a)", "1.")
                            # We use search instead of match to find it anywhere in the span
                            contains_option = bool(re.search(r'[\(\[]?[a-dA-D0-9][\.\)\]]', text))
                            
                            # NEW: If it's a known English word/month, ignore the font flag
                            common_eng = any(w in text.lower() for w in ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec", "thursday", "monday", "tuesday", "wednesday", "friday", "saturday", "sunday"])

                            if contains_option or common_eng:
                                # Keep it!
                                line_text += " " + text
                            elif not is_hindi_font and not has_hindi_unicode and not is_garbled:
                                # Regular English logic
                                line_text += " " + text
                        
                        clean_line = line_text.strip()
                        # NEW: Clean up trailing slashes and common artifacts
                        if clean_line.endswith('/'):
                            clean_line = clean_line[:-1].strip()
                        
                        if clean_line:
                            # Much more lenient alphanumeric check
                            # Only filter if it's purely noise (e.g. "!!! @@@")
                            alnum_count = sum(1 for c in clean_line if c.isalnum())
                            if len(clean_line) > 2 and alnum_count / len(clean_line) < 0.2:
                                # Exception: if it contains an option label, preserve it anyway
                                if not bool(re.search(r'[\(\[]?[a-dA-D0-9][\.\)\]]', clean_line)):
                                    continue
                            
                            extracted_english_lines.append(clean_line)
        
        doc.close()
        
        full_text = "\n".join(extracted_english_lines)
        return jsonify({"english_text": full_text})
        
    except Exception as e:
        return jsonify({"error": f"PDF Extraction Error: {str(e)}"}), 500

def translate_with_groq(text):
    """Translate text using Groq API."""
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
                {"role": "system", "content": "You are a professional translator specializing in English to Bengali. Maintain exact structure."},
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
    
    # Split text into chunks of ~5000 characters to allow AI enough space for complete translation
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

@app.route('/generate_pdf', methods=['POST'])
def generate_pdf():
    data = request.json
    english_text = data.get("english_text", "")
    bengali_text = data.get("bengali_text", "")
    
    pdf = FPDF()
    pdf.set_auto_page_break(auto=True, margin=15)
    
    font_path = os.path.join("fonts", "NotoSansBengali-Regular.ttf")
    has_font = os.path.exists(font_path)

    # PAGE 1: ENGLISH
    pdf.add_page()
    pdf.set_font("helvetica", "B", 16)
    pdf.cell(0, 10, "Extracted English Text", ln=True, align='C')
    pdf.ln(10)
    pdf.set_font("helvetica", size=11)
    pdf.multi_cell(0, 10, txt=english_text)

    # PAGE 2: BENGALI
    pdf.add_page()
    if has_font:
        pdf.add_font("Bengali", "", font_path)
        pdf.set_font("Bengali", size=16)
        pdf.cell(0, 10, "অনূদিত বাংলা টেক্সট (Translated Bengali Text)", ln=True, align='C')
        pdf.ln(10)
        pdf.set_font("Bengali", size=12)
    else:
        pdf.set_font("helvetica", "B", 16)
        pdf.cell(0, 10, "Translated Bengali Text (Font Missing)", ln=True, align='C')
        pdf.ln(10)
        pdf.set_font("helvetica", size=11)
        
    pdf.multi_cell(0, 10, txt=bengali_text)
    
    output_path = os.path.join(app.config['UPLOAD_FOLDER'], "translated_result.pdf")
    pdf.output(output_path)
    
    return send_file(output_path, as_attachment=True)

if __name__ == '__main__':
    app.run(debug=True, port=5000)
