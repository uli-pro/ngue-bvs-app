# This file was developed with assistance from Claude Code (Anthropic)
# for implementation, debugging, and code optimization.
# Core design decisions and project architecture are original work.
# All code is understood and can be explained by the author.

import os
from flask import Flask, render_template, request, redirect, url_for, flash, session, jsonify, send_file, send_from_directory, abort
from flask_session import Session
from flask_sqlalchemy import SQLAlchemy
from flask_wtf import CSRFProtect
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from werkzeug.middleware.proxy_fix import ProxyFix
from dotenv import load_dotenv
from datetime import datetime, timedelta
import secrets
import time

# Cache-Busting: Wird beim App-Start generiert, ändert sich bei jedem Neustart
CACHE_BUST = str(int(time.time()))


# Load environment variables
load_dotenv()

# Configure application
app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)


# Load configuration from environment
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", secrets.token_hex(32))
app.config["SQLALCHEMY_DATABASE_URI"] = os.environ.get("SQLALCHEMY_DATABASE_URI")
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

# Zweite, getrennte Datenbank für die Weihnachtskarten-Aktion (eigener DB-User ohne
# Rechte auf der Spenden-DB). Fehlt die Variable, ist das Formular nicht verfügbar,
# der Rest der App läuft normal.
_karten_uri = os.environ.get("KARTEN_DATABASE_URI")
if _karten_uri:
    app.config["SQLALCHEMY_BINDS"] = {"karten": _karten_uri}
app.config["KARTEN_DB_AVAILABLE"] = bool(_karten_uri)
# Mindestzeit zwischen Laden und Absenden des Kartenformulars (Bot-Schutz)
app.config["CARD_FORM_MIN_SECONDS"] = int(os.environ.get("CARD_FORM_MIN_SECONDS", "3"))

# Admin notification configuration
app.config["ADMIN_EMAIL"] = os.environ.get("ADMIN_EMAIL")
app.config["ADMIN_EMAILS"] = os.environ.get("ADMIN_EMAILS", "")

# Certificate storage configuration
app.config['CERTIFICATE_STORAGE_PATH'] = os.path.join(os.getcwd(), 'certificates')
app.config['PDF_TEMPLATE_PATH'] = 'templates/certificates'

# Email configuration now handled directly by email_service.py using IONOS SMTP

# Ensure templates are auto-reloaded
app.config["TEMPLATES_AUTO_RELOAD"] = True

# Initialize extensions
from models import db, Person, Verse, Donation, VerseReservation, Certificate, MagicLinkToken, BookPriority, CampaignUrl, SpeakerRequest, CardCampaign, CardRequest
from book_names import get_publication_notice
from sqlalchemy import text, func
from stripe_service import StripeService, StripeError
from pdf_service import PDFGeneratorService, PDFGenerationError
from hubspot_service import HubSpotService
import stripe
db.init_app(app)

# Import admin blueprint
from admin import init_admin

# Initialize PDF Generator Service
pdf_service = PDFGeneratorService()
pdf_service.init_app(app)

# Initialize Email Service
from email_service import email_service
email_service.init_app(app)

# Configure session to use database (production-ready)
app.config["SESSION_PERMANENT"] = True  # Make sessions permanent so they get expiry dates
app.config["SESSION_TYPE"] = "sqlalchemy"
app.config["SESSION_SQLALCHEMY"] = db
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=31)  # Set session lifetime

# CSRF Protection  
csrf = CSRFProtect(app)
# Note: Stripe webhook routes use @csrf.exempt decorator individually

# Rate Limiting
limiter = Limiter(
    app=app,
    key_func=get_remote_address,
    default_limits=["1000 per hour"]
)

# Initialize and register admin blueprint
admin_bp = init_admin(app)
app.register_blueprint(admin_bp)

# Session Security (development-safe)
if app.debug:
    # Development: HTTP-friendly settings
    app.config["SESSION_COOKIE_SECURE"] = False
else:
    # Production: HTTPS-only settings
    app.config["SESSION_COOKIE_SECURE"] = True

# Security settings for all environments
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = 'Lax'


# Initialize Flask-Session
sess = Session(app)

# Create sessions table if it doesn't exist
with app.app_context():
    try:
        # This creates the sessions table if it doesn't exist
        sess.app.session_interface.db.create_all()
    except Exception as e:
        # Table might already exist, that's fine
        print(f"Sessions table initialization: {e}")


# Custom filter for currency formatting
@app.template_filter('currency')
def currency_filter(value):
    """Format value as EUR currency."""
    return f"{value:,.2f} €".replace(",", "X").replace(".", ",").replace("X", ".")


# Plausible Analytics Configuration
app.config['PLAUSIBLE_ENABLED'] = os.getenv('PLAUSIBLE_ENABLED', 'false').lower() == 'true'
app.config['PLAUSIBLE_DOMAIN'] = os.getenv('PLAUSIBLE_DOMAIN', '')
app.config['PLAUSIBLE_SCRIPT_URL'] = os.getenv('PLAUSIBLE_SCRIPT_URL', '')


# Context processor to inject current year and cache-busting parameter
@app.context_processor
def inject_context():
    return {
        'current_year': datetime.now().year,
        'cache_bust': CACHE_BUST,
        'plausible_enabled': app.config['PLAUSIBLE_ENABLED'],
        'plausible_domain': app.config['PLAUSIBLE_DOMAIN'],
        'plausible_script_url': app.config['PLAUSIBLE_SCRIPT_URL']
    }


# ==========================================
# CART VALIDATION AND RECOVERY FUNCTIONS
# ==========================================

def validate_cart_item(item):
    """Validate cart item structure and content."""
    
    if not isinstance(item, dict):
        return False
    
    required_fields = ['verse_id', 'donor_data', 'amount']
    
    # Check required fields exist
    for field in required_fields:
        if field not in item:
            return False
    
    # Check field types and values
    try:
        verse_id = int(item['verse_id'])
        if verse_id <= 0:
            return False
    except (ValueError, TypeError):
        return False
    
    
    if not isinstance(item['donor_data'], dict):
        return False
    
    try:
        amount = float(item['amount'])
        if amount <= 0:
            return False
    except (ValueError, TypeError):
        return False
    
    return True


def sanitize_cart(cart):
    """Clean up cart by removing invalid items."""
    original_count = len(cart) if isinstance(cart, list) else 0
    
    if not isinstance(cart, list):
        return []
    
    valid_items = []
    invalid_count = 0
    for i, item in enumerate(cart):
        if validate_cart_item(item):
            # Ensure currency field exists
            if 'currency' not in item:
                item['currency'] = 'EUR'
            valid_items.append(item)
        else:
            invalid_count += 1
    
    
    return valid_items


def flash_verse_unavailable(verse):
    """Explain why a verse can no longer be sponsored.

    Two reasons: someone else got there first, or the verse's book has been
    published in the meantime. The second case needs its own wording — telling
    a visitor the verse is "already sponsored" would be plain wrong.
    """
    if verse.is_translated:
        flash(
            f"{get_publication_notice(verse.book)} "
            "Bitte wählen Sie einen Vers aus einem der noch nicht übersetzten Bücher.",
            "warning"
        )
    else:
        flash(
            "Dieser Vers wurde inzwischen gesponsert. Bitte wählen Sie einen anderen.",
            "warning"
        )


def handle_corrupted_session():
    """Handle corrupted session data gracefully."""
    
    try:
        # Initialize empty cart if missing or corrupted
        if 'cart' not in session or not isinstance(session['cart'], list):
            session['cart'] = []
        else:
            # Sanitize existing cart
            old_size = len(session['cart'])
            session['cart'] = sanitize_cart(session['cart'])
            new_size = len(session['cart'])
            
            if old_size != new_size:
                pass
        
        session.modified = True
        
    except Exception as e:
        # If all else fails, reset cart completely
        
        session['cart'] = []
        session.modified = True
        app.logger.error(f"Session corruption recovery failed: {e}")


# ==========================================
# SPONSORING STATISTICS
# ==========================================

# Feste Verszahlen der Bibel (Zählung der Schlachter 1951)
NT_VERSES = 7958                              # Neues Testament, vollständig übersetzt
AT_VERSES = 23186                             # Altes Testament, gesamt
TOTAL_BIBLE_VERSES = NT_VERSES + AT_VERSES    # 31.144


def get_sponsoring_stats():
    """Kennzahlen für Startseite, Transparenzseite und Erfolgsseite.

    Bezugsgröße ist nicht die gesamte Verstabelle, sondern was überhaupt je
    gesponsert werden konnte: die noch verfügbaren Verse plus alle bereits
    gesponserten. Verse erschienener Bücher fallen so aus dem Angebot, ohne
    dass die dort schon übernommenen Patenschaften aus der Zählung
    verschwinden.

    Der Betrag stammt aus den tatsächlichen Spenden, nicht aus
    "gesponserte Verse × 100 €" — seit den Bulk-Spenden zu Sonderpreisen
    stimmen die beiden nicht mehr überein.

    Returns:
        tuple: (stats, bible_stats) für die Templates
    """
    available_verses = Verse.sponsorable().count()
    sponsored_verses = Verse.query.filter_by(is_sponsored=True).count()
    total_verses = available_verses + sponsored_verses

    total_amount = db.session.query(
        func.sum(Donation.total_amount)
    ).filter_by(payment_status='completed').scalar() or 0

    stats = {
        'total_verses': total_verses,
        'sponsored_verses': sponsored_verses,
        'available_verses': available_verses,
        'percentage': round(sponsored_verses / total_verses * 100, 1) if total_verses else 0,
        'total_amount': total_amount
    }

    # Noch zu übersetzen ist alles, was nicht als erschienen markiert ist —
    # auch die bereits gesponserten Verse, denn eine Patenschaft ersetzt die
    # Übersetzungsarbeit nicht.
    #
    # Was gar nicht in der Tabelle steht, gilt damit als übersetzt: Genesis
    # bis Ester, Psalmen und Sprüche. Einzige Ausnahme ist Jona — fertig
    # übersetzt, aber noch nicht veröffentlicht und nie Teil des
    # Datenbestands. Seine 48 Verse zählen hier zu Unrecht als übersetzt,
    # was 0,2 Prozentpunkte ausmacht und bewusst so belassen wurde. Sobald
    # Jona erscheint, stimmt die Zahl von selbst wieder.
    at_still_to_translate = Verse.query.filter_by(is_translated=False).count()
    at_already_translated = AT_VERSES - at_still_to_translate
    total_translated = NT_VERSES + at_already_translated

    bible_stats = {
        'total_bible_verses': TOTAL_BIBLE_VERSES,
        'total_translated': total_translated,
        'total_remaining': at_still_to_translate,
        'bible_percentage': round(total_translated / TOTAL_BIBLE_VERSES * 100, 1),
        'nt_verses': NT_VERSES,
        'at_verses': AT_VERSES,
        'at_already_translated': at_already_translated,
        'at_still_to_translate': at_still_to_translate,
        'at_percentage': round(at_already_translated / AT_VERSES * 100, 1)
    }

    return stats, bible_stats


# ==========================================
# INDEX PAGE ROUTES
# ==========================================

@app.route("/")
def index():
    """Show homepage"""
    stats, bible_stats = get_sponsoring_stats()

    return render_template("index.html", stats=stats, bible_stats=bible_stats)

# ==========================================
# INFORMATION PAGES ROUTES
# ==========================================

@app.route("/ueber-ngue")
def ueber_ngue():
    """About NGÜ page"""
    return render_template("ueber-ngue.html")

@app.route("/ueber-partner")
def ueber_partner():
    """About our partners page - combined view of Stiftung and Verlage"""
    return render_template("ueber-partner.html")

@app.route("/faq")
def faq():
    """FAQ page"""
    stats, bible_stats = get_sponsoring_stats()

    return render_template("faq.html", stats=stats, bible_stats=bible_stats)

# ==========================================
# VERS-AUSWAEHLEN-ROUTES
# ==========================================

@app.route("/vers-auswaehlen")
def vers_auswaehlen():
    """Verse selection page with session-based persistence"""
    # Cleanup expired reservations periodically (security/performance)
    try:
        VerseReservation.cleanup_expired()
    except Exception:
        pass  # Silent cleanup failure, don't break user experience
    
    # Check ob "andere Verse" explizit angefordert
    refresh_verses = request.args.get('refresh') == 'true'
    
    # Get verses already in cart to exclude them
    cart_verse_ids = []
    if 'cart' in session:
        cart_verse_ids = [item['verse_id'] for item in session['cart']]
    
    if 'featured_verse_ids' not in session:
        # Erste Auswahl - exclude cart items
        featured_verses = Verse.get_adaptive_featured_verses(3, exclude_ids=cart_verse_ids)
        session['featured_verse_ids'] = [v.id for v in featured_verses]
        session['shown_verse_ids'] = [v.id for v in featured_verses]  # Track all shown verses
    elif refresh_verses:
        # "Andere Verse anzeigen" - exclude ALL previously shown verses AND cart items
        all_shown_ids = session.get('shown_verse_ids', [])
        exclude_ids = list(set(all_shown_ids + cart_verse_ids))
        featured_verses = Verse.get_adaptive_featured_verses(3, exclude_ids=exclude_ids)
        
        if len(featured_verses) == 0:
            # Keine neuen Verse verfügbar - reset und zeige erste wieder
            featured_verses = Verse.get_adaptive_featured_verses(3)
            session['shown_verse_ids'] = [v.id for v in featured_verses]
        else:
            # Füge neue Verse zur "bereits gezeigt" Liste hinzu
            session['shown_verse_ids'] = all_shown_ids + [v.id for v in featured_verses]
        
        session['featured_verse_ids'] = [v.id for v in featured_verses]
    else:
        # Bestehende Session-Verse laden
        verse_ids = session['featured_verse_ids']
        featured_verses = Verse.query.filter(Verse.id.in_(verse_ids)).all()
        
        # Check ob Verse zwischenzeitlich gesponsert wurden oder bereits im Warenkorb sind
        cart_verse_ids = []
        if 'cart' in session:
            cart_verse_ids = [item['verse_id'] for item in session['cart']]
        
        available_verses = [v for v in featured_verses if v.is_sponsorable and v.id not in cart_verse_ids]
        
        if len(available_verses) < len(featured_verses):
            # Ersetze gesponserte/bereits im Korb befindliche Verse
            missing_count = len(featured_verses) - len(available_verses)
            all_shown_ids = session.get('shown_verse_ids', [])
            exclude_ids = list(set(all_shown_ids + cart_verse_ids))
            
            new_verses = Verse.get_adaptive_featured_verses(
                missing_count, exclude_ids=exclude_ids
            )
            
            featured_verses = available_verses + new_verses
            session['featured_verse_ids'] = [v.id for v in featured_verses]
            # Update shown_verse_ids
            session['shown_verse_ids'] = list(set(all_shown_ids + [v.id for v in new_verses]))
    
    return render_template("vers-auswaehlen.html", 
                         featured_verses=featured_verses)

# ==========================================
# VERSE SEARCH ROUTES
# ==========================================

@app.route("/vers-auswaehlen/referenz")
def vers_auswaehlen_referenz():
    """Reference search page"""
    return render_template("vers-auswaehlen-referenz.html")

@app.route("/vers-auswaehlen/keyword")
def vers_auswaehlen_keyword():
    """Keyword search page"""
    return render_template("vers-auswaehlen-keyword.html")

# ==========================================
# REFERENCE SEARCH API ROUTES
# ==========================================

@app.route("/api/verse/reference/<book>/<int:chapter>/<int:verse_num>")
@csrf.exempt  # GET requests don't need CSRF protection
def api_verse_by_reference(book, chapter, verse_num):
    """API endpoint for verse reference search with enhanced error handling."""
    # Input validation
    if not book or not book.strip():
        return {
            'success': False,
            'error': 'Book name is required'
        }, 400
    
    if chapter <= 0 or verse_num <= 0:
        return {
            'success': False,
            'error': 'Chapter and verse numbers must be positive'
        }, 400
    
    if chapter > 200 or verse_num > 200:  # Reasonable limits
        return {
            'success': False,
            'error': 'Chapter or verse number seems too large'
        }, 400
    
    try:
        verse = Verse.get_by_reference(book, chapter, verse_num)
        
        if not verse:
            return {
                'success': False,
                'error': f'Verse {book} {chapter}:{verse_num} not found in database',
                'suggestion': 'Please check the book name, chapter and verse numbers'
            }, 404
        
        # A verse can be unavailable for two reasons: it already has a sponsor,
        # or its book has been published. Both get alternatives offered.
        if verse.is_sponsored:
            unavailable_reason = 'sponsored'
        elif verse.is_translated:
            unavailable_reason = 'published'
        else:
            unavailable_reason = None

        response_data = {
            'success': True,
            'verse': {
                'id': verse.id,
                'book': verse.book,
                'chapter': verse.chapter,
                'verse': verse.verse,
                'text': verse.text,
                'reference': verse.reference,
                'german_reference': verse.german_reference,
                'positivity_score': verse.positivity_score,
                'is_sponsored': verse.is_sponsored,
                'is_sponsorable': verse.is_sponsorable,
                'unavailable_reason': unavailable_reason,
                'unavailable_notice': get_publication_notice(verse.book),
                'url_slug': verse.url_slug
            }
        }

        # Add similar verses if this one can no longer be sponsored
        if not verse.is_sponsorable:
            similar_verses = verse.find_similar_verses(limit=3, positivity_tolerance=10)
            response_data['similar_verses'] = [
                {
                    'id': alt.id,
                    'reference': alt.reference,
                    'german_reference': alt.german_reference,
                    'text': alt.text,  # Show full text for alternative verses
                    'positivity_score': alt.positivity_score,
                    'url_slug': alt.url_slug
                }
                for alt in similar_verses
            ]
        
        return response_data
        
    except Exception as e:
        app.logger.error(f"Error in verse reference search: {e}")
        return {
            'success': False,
            'error': 'Internal server error occurred while searching for verse'
        }, 500

@app.route("/api/verse/<int:verse_id>/similar")
@csrf.exempt  # GET requests don't need CSRF protection
def api_similar_verses(verse_id):
    """Get similar verses for a sponsored verse"""
    try:
        verse = Verse.query.get(verse_id)
        if not verse:
            return {
                'success': False,
                'error': 'Verse not found'
            }, 404
        
        alternatives = verse.find_similar_verses(limit=3, positivity_tolerance=10)
        
        alternatives_data = []
        for alt in alternatives:
            alternatives_data.append({
                'id': alt.id,
                'book': alt.book,
                'chapter': alt.chapter,
                'verse': alt.verse,
                'text': alt.text,
                'reference': alt.reference,
                'positivity_score': alt.positivity_score,
                'url_slug': alt.url_slug
            })
        
        return {
            'success': True,
            'original_verse': {
                'id': verse.id,
                'reference': verse.reference,
                'german_reference': verse.german_reference,
                'is_sponsored': verse.is_sponsored
            },
            'alternatives': alternatives_data
        }
    except Exception as e:
        return {
            'success': False,
            'error': 'Internal server error'
        }, 500

@app.route("/api/verse/books")
@csrf.exempt  # GET requests don't need CSRF protection
def api_verse_books():
    """Get list of all available books in biblical order"""
    try:
        # Get all available books from database
        # Only books that still have sponsorable verses — published books drop
        # out of the reference search entirely.
        available_books_query = db.session.query(Verse.book.distinct()).filter(
            Verse.is_translated == False
        ).all()
        available_books = {book[0] for book in available_books_query if book[0]}
        
        # Biblical order for Old Testament books
        biblical_order = [
            # Missing: GEN, EXO, LEV, NUM, DEU, JOS, JDG, RUT, 1SA, 2SA (not in our AT-only dataset)
            '1KI',      # 1.Könige  
            '2KI',      # 2.Könige
            '1CH',      # 1.Chronik
            '2CH',      # 2.Chronik
            'EZR',      # Esra
            'NEH',      # Nehemia  
            'EST',      # Esther
            'JOB',      # Hiob
            # Missing: PSA, PRO (not in available books)
            'ECC',      # Prediger
            'SNG',      # Hoheslied
            'ISA',      # Jesaja
            'JER',      # Jeremia
            'LAM',      # Klagelieder
            'EZK',      # Hesekiel
            'DAN',      # Daniel
            'HOS',      # Hosea
            'JOL',      # Joel
            'AMO',      # Amos
            'OBA',      # Obadja
            # Missing: JON (not in available books)
            'MIC',      # Micha
            'NAM',      # Nahum
            'HAB',      # Habakuk
            'ZEP',      # Zefanja
            'HAG',      # Haggai
            'ZEC',      # Sacharja
            'MAL'       # Maleachi
        ]
        
        # Return only books that exist in database, in biblical order with German names
        from book_names import get_german_book_name
        
        book_list = []
        for book in biblical_order:
            if book in available_books:
                book_list.append({
                    'code': book,
                    'german_name': get_german_book_name(book)
                })
        
        return {
            'success': True,
            'books': book_list
        }
    except Exception as e:
        return {
            'success': False,
            'error': 'Internal server error'
        }, 500

@app.route("/api/verse/chapters/<book>")
@csrf.exempt  # GET requests don't need CSRF protection
def api_verse_chapters(book):
    """Get list of chapters for a specific book"""
    try:
        book_upper = book.upper()
        chapters = db.session.query(Verse.chapter.distinct()).filter(
            Verse.book == book_upper,
            Verse.is_translated == False
        ).order_by(Verse.chapter).all()
        
        chapter_list = [chapter[0] for chapter in chapters if chapter[0]]
        
        return {
            'success': True,
            'chapters': chapter_list
        }
    except Exception as e:
        return {
            'success': False,
            'error': 'Internal server error'
        }, 500

@app.route("/api/verse/verses/<book>/<int:chapter>")
@csrf.exempt  # GET requests don't need CSRF protection
def api_verse_verses(book, chapter):
    """Get list of verses for a specific book and chapter"""
    try:
        book_upper = book.upper()
        verses = db.session.query(Verse.verse.distinct()).filter(
            Verse.book == book_upper,
            Verse.chapter == chapter,
            Verse.is_translated == False
        ).order_by(Verse.verse).all()
        
        verse_list = [verse[0] for verse in verses if verse[0]]
        
        return {
            'success': True,
            'verses': verse_list
        }
    except Exception as e:
        return {
            'success': False,
            'error': 'Internal server error'
        }, 500

# ==========================================
# KEYWORD SEARCH API ROUTE
# ==========================================

@app.route("/api/verse/search/keyword", methods=["POST"])
def api_keyword_search():
    """Keyword search API with positivity-based ranking and pagination"""
    try:
        # Validate request
        if not request.is_json:
            return {
                'success': False,
                'error': 'Request must be JSON'
            }, 400
        
        data = request.get_json()
        query = data.get('query', '').strip()
        offset = data.get('offset', 0)
        
        # Validate parameters
        if not query:
            return {
                'success': False,
                'error': 'Query parameter is required'
            }, 400
        
        if len(query) < 2:
            return {
                'success': False,
                'error': 'Query must be at least 2 characters long'
            }, 400
        
        if offset < 0:
            offset = 0
        
        # Session management für Pagination
        if 'keyword_search' not in session or session['keyword_search'].get('query') != query:
            # Neue Suche oder geänderte Query - Session zurücksetzen
            session['keyword_search'] = {
                'query': query,
                'shown_verse_ids': [],
                'all_result_ids': None
            }
        
        search_session = session['keyword_search']
        
        # Wenn noch keine Gesamtergebnisse geladen wurden
        if search_session['all_result_ids'] is None:
            # Führe Hybrid-Suche durch
            all_results = Verse.search_hybrid(query, limit=100)
            
            # Nach kombiniertem Score sortieren (Positivity + Search Score)
            scored_results = []
            for verse in all_results:
                if verse.is_sponsorable:  # Nur noch sponsorbare Verse
                    # Kombinierter Score: 40% Search relevance + 60% Positivity
                    search_relevance = 1.0  # Placeholder - alle Hybrid-Ergebnisse sind relevant
                    positivity_normalized = (verse.positivity_score or 0) / 100.0
                    combined_score = 0.4 * search_relevance + 0.6 * positivity_normalized
                    scored_results.append((verse, combined_score))
            
            # Nach kombiniertem Score sortieren (höchste zuerst)
            scored_results.sort(key=lambda x: x[1], reverse=True)
            
            # Nur die Verse-IDs speichern für Pagination
            search_session['all_result_ids'] = [verse.id for verse, score in scored_results]
            session.modified = True
        
        # Paginierung: 3 Verse ab Offset
        all_ids = search_session['all_result_ids']
        page_ids = all_ids[offset:offset + 3]
        
        # Verse laden
        if page_ids:
            # Lade Verse in der korrekten Reihenfolge
            verses_dict = {v.id: v for v in Verse.query.filter(Verse.id.in_(page_ids)).all()}
            verses = [verses_dict[vid] for vid in page_ids if vid in verses_dict]
        else:
            verses = []
        
        # Update shown_verse_ids
        search_session['shown_verse_ids'].extend([v.id for v in verses])
        session.modified = True
        
        # Response zusammenbauen
        verses_data = []
        for verse in verses:
            verses_data.append({
                'id': verse.id,
                'book': verse.book,
                'chapter': verse.chapter,
                'verse': verse.verse,
                'text': verse.text,
                'reference': verse.reference,
                'german_reference': verse.german_reference,
                'positivity_score': verse.positivity_score,
                'is_sponsored': verse.is_sponsored,
                'url_slug': verse.url_slug
            })
        
        # Prüfe ob weitere Verse verfügbar sind
        has_more = (offset + 3) < len(all_ids)
        
        return {
            'success': True,
            'query': query,
            'verses': verses_data,
            'has_more': has_more,
            'total_found': len(all_ids),
            'offset': offset
        }
        
    except Exception as e:
        app.logger.error(f"Error in keyword search: {e}")
        return {
            'success': False,
            'error': 'Internal server error occurred'
        }, 500



# ==========================================
# VERSE CONFIRMATION ROUTES
# ==========================================

@app.route("/vers/<verse_id>/spendenart", methods=["GET", "POST"])
def vers_spendenart(verse_id):
    """Direct redirect to donation data collection - no type selection needed"""
    # Parse verse_id (z.B. "jesaja-43-1" → book="JESAJA", chapter=43, verse=1)
    parts = verse_id.rsplit('-', 2)
    if len(parts) != 3:
        flash("Ungültige Vers-Referenz.", "error")
        return redirect(url_for("vers_auswaehlen"))
    
    try:
        book = parts[0].upper()
        chapter = int(parts[1])
        verse_num = int(parts[2])
    except ValueError:
        flash("Ungültige Vers-Referenz.", "error")
        return redirect(url_for("vers_auswaehlen"))
    
    # Finde Vers in DB
    verse = Verse.query.filter_by(
        book=book, 
        chapter=chapter, 
        verse=verse_num
    ).first()
    
    if not verse:
        flash("Dieser Vers wurde nicht gefunden.", "error")
        return redirect(url_for("vers_auswaehlen"))
    
    # Check if still available
    if not verse.is_sponsorable:
        flash_verse_unavailable(verse)
        return redirect(url_for("vers_auswaehlen"))
    
    # Create or extend reservation
    try:
        reservation = VerseReservation.create_or_update(
            verse.id, session.sid, minutes=15
        )
        session['selected_verse_id'] = verse.id
        session['reservation_id'] = reservation.id
        session.modified = True
    except Exception as e:
        flash("Dieser Vers ist derzeit von einer anderen Person reserviert. Bitte wählen Sie einen anderen Vers oder versuchen Sie es später noch einmal.", "warning")
        return redirect(url_for("vers_auswaehlen"))

    # Direct redirect to checkout_spendendaten
    return redirect(url_for("checkout_spendendaten"))

@app.route("/vers/<int:verse_id>/spendenart", methods=["GET", "POST"])
def vers_spendenart_by_id(verse_id):
    """Direct redirect to donation data collection (by numeric ID)"""
    # Find verse by numeric ID
    verse = Verse.query.get(verse_id)
    
    if not verse:
        flash("Dieser Vers wurde nicht gefunden.", "error")
        return redirect(url_for("vers_auswaehlen"))
    
    # Check if still available
    if not verse.is_sponsorable:
        flash_verse_unavailable(verse)
        return redirect(url_for("vers_auswaehlen"))
    
    # Create or extend reservation
    try:
        reservation = VerseReservation.create_or_update(
            verse.id, session.sid, minutes=15
        )
        session['selected_verse_id'] = verse.id
        session['reservation_id'] = reservation.id
        session.modified = True
    except Exception as e:
        flash("Dieser Vers ist derzeit von einer anderen Person reserviert. Bitte wählen Sie einen anderen Vers oder versuchen Sie es später noch einmal.", "warning")
        return redirect(url_for("vers_auswaehlen"))

    # Direct redirect to checkout_spendendaten
    return redirect(url_for("checkout_spendendaten"))

# ==========================================
# CHECKOUT ROUTES
# ==========================================

@app.route("/spendenkorb")
def spendenkorb():
    """Donation cart page showing all selected verses"""
    
    # Handle corrupted session data gracefully
    handle_corrupted_session()
    
    # Initialize cart if it doesn't exist
    if 'cart' not in session:
        session['cart'] = []
    
    # Load verse data for all items in cart
    cart_items = []
    total_amount = 0
    expired_count = 0
    
    
    # Check and update reservations for cart items
    for i, item in enumerate(session['cart']):
        # Load verse data
        verse = Verse.query.get(item['verse_id'])
        if not verse:
            continue
            
        # Verse im Cart sind dauerhaft reserviert - extend existing reservations
        reservation_valid = True
        if item.get('reservation_id'):
            try:
                reservation = VerseReservation.query.get(item['reservation_id'])
                if reservation:
                    # Extend reservation for cart items (they stay reserved)
                    reservation.extend_reservation(60)  # 1 hour extension for cart items
                else:
                    # Reservation was deleted - recreate it for cart item
                    try:
                        new_reservation = VerseReservation.create_or_update(
                            verse.id, session.sid, minutes=60
                        )
                        item['reservation_id'] = new_reservation.id
                        session.modified = True
                    except Exception:
                        # If we can't recreate reservation, verse might be taken
                        reservation_valid = False
                        expired_count += 1
            except Exception:
                # Try to recreate reservation
                try:
                    new_reservation = VerseReservation.create_or_update(
                        verse.id, session.sid, minutes=60
                    )
                    item['reservation_id'] = new_reservation.id
                    session.modified = True
                except Exception:
                    reservation_valid = False
                    expired_count += 1
        
        cart_item_display = {
            'index': i,
            'verse': verse,
            'donor_data': item.get('donor_data', {}),
            'amount': item['amount'],
            'currency': item.get('currency', 'EUR'),
            'reservation_valid': reservation_valid
        }
        cart_items.append(cart_item_display)
        total_amount += item['amount']
    
    # Show helpful message if there are problematic items
    if expired_count > 0:
        flash(f"Achtung: {expired_count} Vers(e) in Ihrem Korb sind zwischenzeitlich nicht mehr verfügbar und müssen entfernt werden.", "danger")
    
    return render_template("spendenkorb.html", 
                         cart_items=cart_items, 
                         total_amount=total_amount,
                         cart_count=len(cart_items))


@app.route("/spendenkorb/entfernen", methods=["POST"])
def cart_remove_item():
    """Remove item from cart via form submission"""
    try:
        # Handle corrupted session data gracefully
        handle_corrupted_session()
        
        item_index = request.form.get('item_index')
        
        if 'cart' not in session or item_index is None:
            flash('Ungültige Anfrage.', 'error')
            return redirect(url_for('spendenkorb'))
        
        # Security: Validate item_index is integer and in valid range
        try:
            item_index = int(item_index)
        except (ValueError, TypeError):
            flash('Ungültiger Versindex.', 'error')
            return redirect(url_for('spendenkorb'))
        
        cart = session['cart']
        if 0 <= item_index < len(cart):
            # Clean up reservation if exists (safely handle already deleted reservations)
            removed_item = cart[item_index]
            if removed_item.get('reservation_id'):
                try:
                    reservation = VerseReservation.query.get(removed_item['reservation_id'])
                    if reservation:
                        db.session.delete(reservation)
                        db.session.commit()
                except Exception:
                    # Reservation might already be deleted by cleanup - that's okay
                    # Continue with cart removal anyway
                    pass
            
            # Remove item from cart
            cart.pop(item_index)
            session['cart'] = cart
            session.modified = True
            
            # Set flash message for success feedback
            flash('Der Vers wurde aus Ihrem Spendenkorb entfernt.', 'success')
        else:
            flash('Vers nicht gefunden.', 'error')
            
        return redirect(url_for('spendenkorb'))
            
    except Exception as e:
        flash('Ein Fehler ist aufgetreten.', 'error')
        return redirect(url_for('spendenkorb'))


@app.route("/admin/cleanup-reservations", methods=["POST"])
@limiter.limit("1 per minute")
def cleanup_reservations():
    """Admin endpoint to cleanup expired reservations"""
    try:
        count = VerseReservation.cleanup_expired()
        return jsonify({
            'success': True, 
            'message': f'Cleaned up {count} expired reservations'
        })
    except Exception as e:
        return jsonify({
            'success': False, 
            'message': f'Cleanup failed: {str(e)}'
        }), 500



# ==========================================
# CONTACT ROUTES
# ==========================================

from itsdangerous import TimestampSigner, BadSignature, SignatureExpired


def _form_token(salt):
    """Signierter Zeitstempel für ein Formular (verstecktes Feld form_token)."""
    return TimestampSigner(app.config["SECRET_KEY"], salt=salt).sign(b"ok").decode()


def _form_too_fast(token, salt, min_seconds):
    """True, wenn der Zeitstempel fehlt, ungültig ist oder das Formular zu schnell abgeschickt wurde.

    Die Spam-Bots vom 19.12.2026 schickten das Kontaktformular 2–4 Sekunden nach dem Laden ab;
    ein Mensch braucht zum Ausfüllen deutlich länger.
    """
    try:
        _, ts = TimestampSigner(app.config["SECRET_KEY"], salt=salt).unsign(
            token or "", max_age=24 * 3600, return_timestamp=True)
    except (BadSignature, SignatureExpired):
        return True
    age = (datetime.now(ts.tzinfo) - ts).total_seconds()
    return age < min_seconds


def _contact_form_too_fast(token):
    return _form_too_fast(token, "kontakt-form", app.config.get("CONTACT_FORM_MIN_SECONDS", 8))


def _render_contact_form(form_data=None):
    return render_template(
        "kontakt.html",
        form_data=form_data or {},
        form_token=_form_token("kontakt-form"),
    )


@app.route("/kontakt", methods=["GET", "POST"])
@limiter.limit("3 per minute", methods=["POST"])
def kontakt():
    """Kontaktformular mit Spamschutz (Rate-Limit, Honeypot, Zeittest), Benachrichtigung an info@."""
    if request.method != "POST":
        return _render_contact_form()

    # Honeypot: Bots füllen das versteckte Feld aus. Erfolg vortäuschen, nichts senden.
    if request.form.get("website"):
        app.logger.warning(f"Honeypot triggered on /kontakt from IP {request.remote_addr}")
        return redirect(url_for("kontakt_danke"))

    f = {
        "name": request.form.get("name", "").strip(),
        "email": request.form.get("email", "").strip(),
        "subject": request.form.get("subject", "").strip(),
        "message": request.form.get("message", "").strip(),
    }

    if _contact_form_too_fast(request.form.get("form_token")):
        app.logger.warning(f"Contact form submitted too fast from IP {request.remote_addr}")
        flash("Das ging sehr schnell. Bitte prüfen Sie Ihre Angaben und senden Sie das Formular noch einmal ab.", "warning")
        return _render_contact_form(f)

    if not f["name"] or not f["email"] or not f["message"]:
        flash("Bitte füllen Sie alle Pflichtfelder aus.", "error")
        return _render_contact_form(f)

    if "@" not in f["email"] or "." not in f["email"].split("@")[-1]:
        flash("Bitte geben Sie eine gültige E-Mail-Adresse ein.", "error")
        return _render_contact_form(f)

    try:
        # Keine Bestätigung an die eingegebene Adresse: Bots nutzten sie,
        # um eigenen Text über unseren Absender zu verschicken (19.12.2026).
        email_service.send_contact_form_email(
            name=f["name"],
            email=f["email"],
            subject=f["subject"] or "Allgemeine Anfrage",
            message=f["message"],
            send_confirmation=False
        )
    except Exception as e:
        app.logger.error(f"Contact form error: {e}")
        flash("Es gab ein Problem beim Versenden Ihrer Nachricht. Bitte versuchen Sie es später erneut.", "error")
        return _render_contact_form(f)

    app.logger.info(f"Contact form submitted by {f['name']} ({f['email']})")
    return redirect(url_for("kontakt_danke"))


@app.route("/kontakt/danke")
def kontakt_danke():
    """Bestätigungsseite nach dem Absenden des Kontaktformulars."""
    return render_template("kontakt-danke.html")

# ==========================================
# REFERENTEN-ANFRAGE (Vortrag / Predigt buchen)
# ==========================================

# Redeausschnitte aus dem Vortrag "Kann man die Bibel überhaupt übersetzen?" (FeG Wetzlar),
# Reihenfolge von Uli festgelegt (16.09.2026), weicht vom Veröffentlichungsplan ab. Dateien liegen unter static/video/,
# Poster unter static/img/ (gleicher Name, .jpg). Nur vorhandene Dateien werden ausgespielt.
SPEAKER_TALK_CLIPS = [
    ('short-01-ehepaar', 'Eine E-Mail an die falsche Adresse …'),
    ('short-07-chef', 'Warum wörtliches Übersetzen so einleuchtend scheint'),
    ('short-08-kommunikation', 'Wie Kommunikation wirklich funktioniert'),
    ('short-02-hebraeer', 'Jeder Übersetzer hat mal einen schlechten Tag'),
    ('short-03-paulus', 'Paulus in Stückchen: Warum viele ihn falsch verstehen'),
    ('short-10-unverstanden', 'Was tun mit Bibelstellen, die man nicht versteht?'),
    ('short-05-stille-post', 'Ist die Bibel stille Post über 2000 Jahre?'),
    ('short-06-jesaja', '1100 Jahre später: 99 Prozent identisch'),
    ('short-09-hirte', 'Der Herr ist mein Hirte: Was Israel dabei hörte'),
    ('short-11-interpretation', 'Ist Übersetzung immer Interpretation?'),
    ('short-04-klagelieder', 'Nach drei Kapiteln Klage kommt dieser Satz'),
    ('short-12-sorgfalt', 'Wie sorgfältig arbeiten Bibelübersetzer?'),
    ('short-13-vertrauen', 'Welcher Bibelübersetzung kann man vertrauen?'),
]

# Werkstatt-Reels von @ngue2029: (Dateiname ohne .mp4, Bibelstelle, Aufhänger).
# Dateien unter static/video/, Poster unter static/img/ (gleicher Name, .jpg).
SPEAKER_WORKSHOP_REELS = [
    ('jer-1-11', 'Jeremia 1,11', 'Mandelzweig oder Wacholder? Wie ein hebräisches Wortspiel ins Deutsche kommt'),
    ('hiob-33-23-24', 'Hiob 33,23-24', 'Einer von tausend: Ein Fürsprecher am Rand des Grabes'),
    ('hiob-29-18', 'Hiob 29,18', 'Ein Phönix in der Bibel?'),
    ('hes-1-10', 'Hesekiel 1,10', 'Warum ist Markus ein Löwe? Die Spur führt zu Hesekiels vier Wesen'),
    ('jer-49-22', 'Jeremia 49,22', 'Ein Adler breitet die Schwingen aus. Tröstlich? Nein, der Moment des Zugriffs'),
    ('hiob-37-20', 'Hiob 37,20', 'Verschlungen, mitgeteilt oder verwirrt? Ein Wort, drei Bedeutungen'),
    ('klgl-3-37', 'Klagelieder 3,37', 'Wer hat das Sagen? Gott allein, oder lässt er Menschen handeln?'),
    ('ester-2-19', 'Ester 2,19', 'Ein zweites Mal junge Frauen? Ein rätselhaftes Wort bleibt stehen'),
]


def _static_file_exists(*parts):
    """Liegt die Datei unter static/? (eigene Funktion, damit Tests sie gezielt patchen können)"""
    return os.path.isfile(os.path.join(app.static_folder, *parts))


def _available_clips(entries):
    """Nur die Clips zurückgeben, deren Videodatei unter static/video liegt."""
    result = []
    for entry in entries:
        name = entry[0]
        if _static_file_exists('video', name + '.mp4'):
            poster = name + '.jpg'
            if not _static_file_exists('img', poster):
                poster = None
            result.append({
                'file': name + '.mp4',
                'poster': poster,
                'reference': entry[1] if len(entry) == 3 else None,
                'title': entry[-1],
            })
    return result


def _speaker_form_context(form_data=None):
    """Gemeinsamer Template-Kontext für die Vortragsseite."""
    return {
        'event_types': SpeakerRequest.EVENT_TYPES,
        'countries': SpeakerRequest.COUNTRIES,
        'photo_choices': SpeakerRequest.PHOTO_CONSENT_CHOICES,
        'form_data': form_data or {},
        'talk_clips': _available_clips(SPEAKER_TALK_CLIPS),
        'workshop_reels': _available_clips(SPEAKER_WORKSHOP_REELS),
        'today': datetime.now().strftime('%Y-%m-%d'),
        'form_token': _form_token("vortrag-form"),
    }


@app.route("/vortrag", methods=["GET", "POST"])
@limiter.limit("3 per minute", methods=["POST"])
def vortrag():
    """Landingpage und Anfrageformular: Ulrich Probst als Referent oder Prediger einladen."""
    if request.method != "POST":
        return render_template("vortrag.html", **_speaker_form_context())

    # Honeypot: Bots füllen das versteckte Feld aus. Erfolg vortäuschen, nichts speichern.
    if request.form.get("website"):
        app.logger.warning(f"Honeypot triggered on /vortrag from IP {request.remote_addr}")
        return redirect(url_for("vortrag_danke"))

    f = {k: (request.form.get(k) or "").strip() for k in [
        "organization", "contact_name", "email", "phone", "postal_code", "city",
        "country", "event_type", "event_date", "preferred_date", "participants", "audience",
        "topic", "tech_available", "photo_consent", "referral_source",
    ]}
    f["privacy"] = bool(request.form.get("privacy"))

    errors = []
    if _form_too_fast(request.form.get("form_token"), "vortrag-form",
                      app.config.get("SPEAKER_FORM_MIN_SECONDS", 8)):
        app.logger.warning(f"Speaker form submitted too fast from IP {request.remote_addr}")
        errors.append("Das ging sehr schnell. Bitte prüfen Sie Ihre Angaben und senden Sie das Formular noch einmal ab.")
    if not f["organization"]:
        errors.append("Bitte geben Sie Ihre Gemeinde oder Organisation an.")
    if not f["contact_name"]:
        errors.append("Bitte geben Sie eine Ansprechperson an.")
    if "@" not in f["email"] or "." not in f["email"].split("@")[-1]:
        errors.append("Bitte geben Sie eine gültige E-Mail-Adresse ein.")
    if not f["city"]:
        errors.append("Bitte geben Sie den Ort der Veranstaltung an.")
    if f["country"] not in dict(SpeakerRequest.COUNTRIES):
        f["country"] = "DE"
    if f["event_type"] not in dict(SpeakerRequest.EVENT_TYPES):
        errors.append("Bitte wählen Sie die Art der Veranstaltung.")
    if not f["topic"]:
        errors.append("Bitte beschreiben Sie kurz Ihr Anliegen oder Themenwunsch.")
    if f["photo_consent"] not in dict(SpeakerRequest.PHOTO_CONSENT_CHOICES):
        f["photo_consent"] = None
    if f["tech_available"] not in ("ja", "nein", "unklar"):
        f["tech_available"] = None
    if not f["privacy"]:
        errors.append("Bitte akzeptiere die Datenschutzerklärung.")
    if len(f["topic"]) > 5000:
        errors.append("Der Themenwunsch ist zu lang (maximal 5000 Zeichen).")
    event_date = None
    if f["event_date"]:
        try:
            event_date = datetime.strptime(f["event_date"], "%Y-%m-%d").date()
        except ValueError:
            errors.append("Der Wunschtermin ist kein gültiges Datum.")

    if errors:
        return render_template("vortrag.html", errors=errors, **_speaker_form_context(f)), 400

    try:
        req = SpeakerRequest(
            organization=f["organization"][:200],
            contact_name=f["contact_name"][:200],
            email=f["email"][:255].lower(),
            phone=f["phone"][:50] or None,
            postal_code=f["postal_code"][:10] or None,
            city=f["city"][:100],
            country=f["country"],
            event_type=f["event_type"],
            event_date=event_date,
            preferred_date=f["preferred_date"][:200] or None,
            participants=f["participants"][:50] or None,
            audience=f["audience"][:200] or None,
            topic=f["topic"],
            tech_available=f["tech_available"],
            photo_consent=f["photo_consent"],
            referral_source=f["referral_source"][:200] or None,
            privacy_consent=True,
            status='neu',
        )
        db.session.add(req)
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        app.logger.error(f"Speaker request could not be saved: {e}")
        errors = ["Es gab ein Problem beim Speichern Ihrer Anfrage. Bitte versuchen Sie es später erneut."]
        return render_template("vortrag.html", errors=errors, **_speaker_form_context(f)), 500

    # Die Anfrage ist gespeichert. Ein Mailfehler darf sie nicht mehr verlieren:
    # nur loggen, der Admin sieht sie in der Liste.
    try:
        admin_url = url_for("admin.speaker_request_detail", request_id=req.id, _external=True)
        email_service.send_speaker_request_email(req, admin_url=admin_url)
    except Exception as e:
        app.logger.error(f"Speaker request #{req.id} saved, but email failed: {e}")

    app.logger.info(f"Speaker request #{req.id} submitted by {req.organization} ({req.email})")
    return redirect(url_for("vortrag_danke"))


@app.route("/vortrag/danke")
def vortrag_danke():
    """Bestätigungsseite nach der Anfrage (löst das Plausible-Ziel 'Vortragsanfrage' aus)."""
    return render_template("vortrag-danke.html")


# =============================================================================
# Weihnachtskarten-Aktion: /weihnachtskarten
# Daten liegen in der getrennten Datenbank (Bind 'karten'), siehe models.py.
# =============================================================================
from itsdangerous import TimestampSigner, BadSignature, SignatureExpired
from sqlalchemy.exc import IntegrityError


def _card_form_signer():
    return TimestampSigner(app.config["SECRET_KEY"], salt="weihnachtskarten-form")


def _card_form_context(campaign, form_data=None, errors=None):
    return {
        'campaign': campaign,
        'remaining': campaign.remaining() if campaign else 0,
        'accepting': campaign.is_accepting() if campaign else False,
        'countries': CardRequest.COUNTRIES,
        'form_data': form_data or {},
        'errors': errors or [],
        'form_token': _card_form_signer().sign(b"ok").decode(),
    }


def _card_form_too_fast(token):
    """True, wenn der Zeitstempel fehlt, ungültig ist oder das Formular zu schnell abgeschickt wurde."""
    min_seconds = app.config.get("CARD_FORM_MIN_SECONDS", 3)
    try:
        _, ts = _card_form_signer().unsign(token or "", max_age=6 * 3600, return_timestamp=True)
    except (BadSignature, SignatureExpired):
        return True
    age = (datetime.now(ts.tzinfo) - ts).total_seconds()
    return age < min_seconds


@app.route("/weihnachtskarten", methods=["GET", "POST"])
@limiter.limit("3 per minute", methods=["POST"])
def weihnachtskarten():
    """Kostenlose Weihnachtskarten bestellen (Instagram-Aktion, ein Set pro Haushalt)."""
    if not app.config.get("KARTEN_DB_AVAILABLE"):
        abort(503)
    campaign = CardCampaign.get()
    if campaign is None:
        app.logger.error("card_campaign row missing in karten database")
        abort(503)

    if request.method != "POST":
        return render_template("weihnachtskarten.html", **_card_form_context(campaign))

    if not campaign.is_accepting():
        return render_template("weihnachtskarten.html", **_card_form_context(campaign)), 200

    # Honeypot: Bots füllen das versteckte Feld aus. Erfolg vortäuschen, nichts speichern.
    if request.form.get("website"):
        app.logger.warning(f"Honeypot triggered on /weihnachtskarten from IP {request.remote_addr}")
        return redirect(url_for("weihnachtskarten_danke"))

    f = {k: (request.form.get(k) or "").strip() for k in [
        "name", "address_extra", "street", "postal_code", "city", "country", "email",
    ]}
    f["newsletter"] = bool(request.form.get("newsletter"))
    f["privacy"] = bool(request.form.get("privacy"))

    errors = []
    if _card_form_too_fast(request.form.get("form_token")):
        errors.append("Das ging zu schnell. Bitte prüfe deine Angaben und sende das Formular noch einmal ab.")
    if len(f["name"]) < 2:
        errors.append("Bitte gib deinen Namen an.")
    if len(f["street"]) < 3 or not any(ch.isdigit() for ch in f["street"]):
        errors.append("Bitte gib Straße und Hausnummer an.")
    if f["country"] not in dict(CardRequest.COUNTRIES):
        errors.append("Wir verschicken nur nach Deutschland, Österreich und in die Schweiz.")
        f["country"] = "DE"
    plz = f["postal_code"].replace(" ", "")
    if not (plz.isdigit() and len(plz) == CardRequest.POSTAL_CODE_LENGTH[f["country"]]):
        errors.append("Die Postleitzahl passt nicht zum gewählten Land.")
    f["postal_code"] = plz
    if len(f["city"]) < 2:
        errors.append("Bitte gib deinen Ort an.")
    if f["email"] and ("@" not in f["email"] or "." not in f["email"].split("@")[-1] or " " in f["email"]):
        errors.append("Die E-Mail-Adresse sieht nicht gültig aus.")
    if f["newsletter"] and not f["email"]:
        errors.append("Für den Newsletter brauchen wir eine E-Mail-Adresse.")
    if not f["privacy"]:
        errors.append("Bitte akzeptiere die Datenschutzerklärung.")

    if errors:
        return render_template("weihnachtskarten.html", **_card_form_context(campaign, f, errors)), 400

    address_key = CardRequest.address_key(f["country"], f["postal_code"], f["street"], f["name"])
    email_key = CardRequest.email_key(f["email"])
    duplicate_message = "Für diese Adresse oder E-Mail-Adresse ist schon eine Bestellung eingetragen. Einmal pro Haushalt, danke fürs Verständnis."

    try:
        # Zeile sperren, damit bei 99 Einträgen nicht zwei gleichzeitig durchrutschen
        locked = CardCampaign.get(for_update=True)
        if not locked.is_accepting():
            db.session.rollback()
            return render_template("weihnachtskarten.html", **_card_form_context(locked)), 200

        # Ähnliche Adresse (Tippfehler, andere PLZ, Teilort): gleicher Nachname → ablehnen,
        # anderer Nachname → annehmen und im Admin markieren (Mehrfamilienhaus möglich)
        similar = CardRequest.find_similar(f["country"], f["postal_code"], f["city"], f["street"])
        surname = CardRequest.surname_key(f["name"])
        if any(o.surname == surname for o in similar):
            db.session.rollback()
            return render_template("weihnachtskarten.html", **_card_form_context(campaign, f, [duplicate_message])), 400
        possible_duplicate_of = similar[0].id if similar else None

        req = CardRequest(
            name=f["name"][:200],
            address_extra=f["address_extra"][:200] or None,
            street=f["street"][:200],
            postal_code=f["postal_code"][:10],
            city=f["city"][:100],
            country=f["country"],
            email=(f["email"][:255].lower() or None),
            newsletter=f["newsletter"] and bool(f["email"]),
            privacy_consent=True,
            dedupe_address=address_key,
            dedupe_email=email_key,
            possible_duplicate_of=possible_duplicate_of,
        )
        db.session.add(req)
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return render_template("weihnachtskarten.html", **_card_form_context(campaign, f, [duplicate_message])), 400
    except Exception as e:
        db.session.rollback()
        app.logger.error(f"Card request could not be saved: {e}")
        errors = ["Es gab ein Problem beim Speichern. Bitte versuch es später noch einmal."]
        return render_template("weihnachtskarten.html", **_card_form_context(campaign, f, errors)), 500

    app.logger.info(f"Card request #{req.id} saved ({req.postal_code} {req.city}, {req.country})"
                    + (f", possible duplicate of #{req.possible_duplicate_of}" if req.possible_duplicate_of else ""))
    return redirect(url_for("weihnachtskarten_danke"))


# Tipp-Aliasse: wer den genauen Namen vergessen hat, landet trotzdem richtig.
# Feste Routen gewinnen in Flask gegen die Kampagnen-Route /<slug>.
CARD_PAGE_ALIASES = [
    "karten", "karte", "kartenset", "kartenaktion", "weihnachtskarte",
    "weihnachtskarten-aktion", "weihnachtskartenaktion", "weihnachten", "xmas", "advent",
]


@app.route("/<any(" + ",".join(f'"{a}"' for a in CARD_PAGE_ALIASES) + "):alias>")
def weihnachtskarten_alias(alias):
    return redirect(url_for("weihnachtskarten"), code=302)


@app.route("/weihnachtskarten/danke")
def weihnachtskarten_danke():
    """Bestätigungsseite (löst das Plausible-Ziel 'Karten bestellt' aus)."""
    return render_template("weihnachtskarten-danke.html")


# ==========================================
# LEGAL ROUTES
# ==========================================

@app.route("/impressum")
def impressum():
    """Imprint page"""
    return render_template("impressum.html")

@app.route("/datenschutz")
def datenschutz():
    """Privacy policy page"""
    return render_template("datenschutz.html")

@app.route("/transparenz")
def transparenz():
    """Transparency page"""
    stats, _ = get_sponsoring_stats()

    return render_template("transparenz.html", stats=stats)


# ==========================================
# SEO ROUTES
# ==========================================

@app.route('/robots.txt')
def robots_txt():
    """Serve robots.txt for search engines"""
    return send_from_directory(app.static_folder, 'robots.txt', mimetype='text/plain')

@app.route('/sitemap.xml')
def sitemap_xml():
    """Serve sitemap.xml for search engines"""
    return send_from_directory(app.static_folder, 'sitemap.xml', mimetype='application/xml')


# ==========================================
# SECURE PDF DOWNLOAD ROUTES
# ==========================================

@app.route('/download/certificate/<int:certificate_id>')
@limiter.limit("10 per minute")
def download_certificate(certificate_id):
    """Sicherer PDF-Download für Zertifikate"""
    
    # Certificate laden
    certificate = Certificate.query.get_or_404(certificate_id)
    
    # Sicherheitsprüfungen
    if not can_access_certificate(certificate):
        abort(403)
    
    # Datei existiert?
    if not certificate.exists_on_disk:
        app.logger.error(f"Certificate file missing: {certificate.file_path}")
        abort(404)
    
    try:
        # PDF-Datei senden
        return send_file(
            certificate.file_path,
            as_attachment=True,
            download_name=certificate.filename,
            mimetype='application/pdf'
        )
    except Exception as e:
        app.logger.error(f"File serving failed: {str(e)}")
        abort(500)

@app.route('/download/tax-receipt/<int:certificate_id>')
@limiter.limit("10 per minute")
def download_tax_receipt(certificate_id):
    """Download für Spendenbescheinigungen"""
    
    certificate = Certificate.query.get_or_404(certificate_id)
    
    # Nur Tax-Receipts erlauben
    if certificate.certificate_type != 'tax_receipt':
        abort(404)
    
    # Gleiche Sicherheitsprüfungen
    if not can_access_certificate(certificate):
        abort(403)
    
    if not certificate.exists_on_disk:
        abort(404)
    
    try:
        return send_file(
            certificate.file_path,
            as_attachment=True,
            download_name=certificate.filename,
            mimetype='application/pdf'
        )
    except Exception as e:
        app.logger.error(f"Tax receipt serving failed: {str(e)}")
        abort(500)

def can_access_certificate(certificate):
    """Prüft ob aktueller User auf Certificate zugreifen darf"""
    
    # Session-basierte Zugriffskontrolle
    session_donations = session.get('completed_donations', [])
    
    # User darf auf Certificate zugreifen wenn:
    # 1. Certificate gehört zu einer Donation aus aktueller Session
    if certificate.donation_id in session_donations:
        return True
    
    # 2. PDFs wurden in aktueller Session generiert
    if session.get('pdfs_generated') and certificate.donation_id in session_donations:
        return True
    
    # 3. Time-based access (PDFs sind 24h nach Generierung verfügbar)
    if certificate.generated_at:
        hours_since_generation = (datetime.utcnow() - certificate.generated_at).total_seconds() / 3600
        if hours_since_generation <= 24:
            return True
    
    return False

def is_pdf_access_valid():
    """Prüft ob PDF-Zugriff noch gültig ist"""
    if 'pdf_access_expires_at' not in session:
        return False
    
    try:
        expires_at = datetime.fromisoformat(session['pdf_access_expires_at'])
        return datetime.utcnow() < expires_at
    except (ValueError, TypeError):
        return False

@app.before_request
def check_pdf_session_expiry():
    """Bereinigt abgelaufene PDF-Sessions automatisch"""
    if 'pdf_access_expires_at' in session and not is_pdf_access_valid():
        cleanup_pdf_session()

def cleanup_pdf_session():
    """Bereinigt PDF-spezifische Session-Daten"""
    keys_to_remove = [
        'completed_donations',
        'pdfs_generated', 
        'pdf_access_granted_at',
        'pdf_access_expires_at'
    ]
    
    for key in keys_to_remove:
        session.pop(key, None)

@app.route('/api/track-download', methods=['POST'])
@limiter.limit("30 per minute")
def api_track_download():
    """Optional tracking endpoint for PDF downloads"""
    try:
        data = request.get_json()
        document_type = data.get('document_type')
        donation_id = data.get('donation_id')
        
        app.logger.info(f"Download tracked: {document_type} for donation {donation_id}")
        return jsonify({'status': 'success'})
    except Exception as e:
        app.logger.warning(f"Download tracking failed: {e}")
        return jsonify({'status': 'ignored'}), 200

# ==========================================
# STRIPE PAYMENT ROUTES
# ==========================================

@app.route("/checkout/zahlung")
def checkout_zahlung():
    """Payment page with Stripe Elements (SEPA preference)"""
    # Validate cart exists and has items
    handle_corrupted_session()
    
    if 'cart' not in session or not session['cart']:
        flash("Ihr Spendenkorb ist leer. Bitte wählen Sie zuerst einen Vers aus.", "warning")
        return redirect(url_for("vers_auswaehlen"))
    
    # Validate all cart items are still available
    cart_items = session['cart']
    unavailable_count = 0
    
    for item in cart_items:
        verse = Verse.query.get(item['verse_id'])
        if not verse or not verse.is_sponsorable:
            unavailable_count += 1

    if unavailable_count > 0:
        flash(f"Achtung: {unavailable_count} Vers(e) in Ihrem Korb sind zwischenzeitlich nicht mehr verfügbar. Bitte aktualisieren Sie Ihren Warenkorb.", "danger")
        return redirect(url_for("spendenkorb"))
    
    # Calculate totals
    total_amount = len(cart_items) * 100  # €100 per verse
    
    # Get person from database (required for new checkout flow)
    if 'checkout_person_id' not in session:
        flash("Bitte füllen Sie zuerst Ihre Daten aus.", "warning")
        return redirect(url_for("checkout_spendendaten"))
    
    person = Person.query.get(session['checkout_person_id'])
    if not person:
        flash("Ihre Daten konnten nicht gefunden werden.", "danger")
        return redirect(url_for("checkout_spendendaten"))
    
    # Load verses for display
    verse_ids = [item['verse_id'] for item in cart_items]
    verses = Verse.query.filter(Verse.id.in_(verse_ids)).all()
    verses_dict = {v.id: v for v in verses}
    
    # Prepare cart display data
    cart_display = []
    for item in cart_items:
        verse = verses_dict.get(item['verse_id'])
        if verse:
            cart_display.append({
                'verse': verse,
                'amount': item['amount']
            })
    
    return render_template("checkout-zahlung.html", 
                         cart_items=cart_display,
                         total_amount=total_amount,
                         person=person,
                         stripe_public_key=os.environ.get('STRIPE_PUBLIC_KEY'))

@app.route("/checkout/create-payment-intent", methods=["POST"])
@limiter.limit("10 per minute")  # Prevent DoS attacks on payment API
def create_payment_intent():
    """Create Stripe PaymentIntent for cart"""
    try:
        # Validate cart
        handle_corrupted_session()
        
        if 'cart' not in session or not session['cart']:
            return jsonify({'error': 'Empty cart'}), 400
        
        cart_items = session['cart']
        
        # Validate all verses are still available
        for item in cart_items:
            verse = Verse.query.get(item['verse_id'])
            if not verse or not verse.is_sponsorable:
                return jsonify({'error': f'Verse {item["verse_id"]} is no longer available'}), 400
        
        # Get person data and create PaymentIntent
        if 'checkout_person_id' not in session:
            return jsonify({'error': 'Invalid person data'}), 400

        person = Person.query.get(session['checkout_person_id'])
        if not person:
            return jsonify({'error': 'Invalid person data'}), 400

        # Get payment type from request (if provided)
        data = request.get_json() or {}
        payment_type = data.get('payment_type')

        # Backend-Validierung: Schweiz + SEPA blockieren
        if payment_type == 'sepa' and person.country == 'CH':
            app.logger.warning(f"SEPA payment blocked for Swiss donor: {person.email}")
            return jsonify({
                'success': False,
                'error': 'SEPA-Lastschrift ist für Schweizer Bankkonten nicht verfügbar. Bitte wählen Sie die Zahlung per Kreditkarte.'
            }), 400

        # Map frontend type to Stripe payment method types
        preferred_payment_methods = None
        if payment_type == 'sepa':
            preferred_payment_methods = ['sepa_debit']
        elif payment_type == 'card':
            preferred_payment_methods = ['card']
        # If no payment_type specified, StripeService will use default ['sepa_debit', 'card']

        # Get existing payment intent and donation from session (if any)
        existing_payment_intent_id = session.get('payment_intent_id')
        existing_donation_id = session.get('current_donation_id')

        # Create or update PaymentIntent with person object directly
        payment_data = StripeService.create_payment_intent(
            cart_items,
            person=person,
            preferred_payment_methods=preferred_payment_methods,
            existing_donation_id=existing_donation_id,
            existing_payment_intent_id=existing_payment_intent_id
        )

        # Store PaymentIntent ID and Donation ID in session for later verification
        session['payment_intent_id'] = payment_data['payment_intent_id']
        session['current_donation_id'] = payment_data['donation_id']
        session.modified = True

        # Log whether we reused or created new
        if payment_data.get('reused'):
            app.logger.info(f"Reused existing PaymentIntent {payment_data['payment_intent_id']} and donation {payment_data['donation_id']}")
        else:
            app.logger.info(f"Created new PaymentIntent {payment_data['payment_intent_id']} and donation {payment_data['donation_id']}")

        return jsonify({
            'success': True,
            'client_secret': payment_data['client_secret'],
            'amount': payment_data['amount'],
            'reused': payment_data.get('reused', False)
        })
        
    except StripeError as e:
        app.logger.error(f"Stripe error creating PaymentIntent: {e}")
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        app.logger.error(f"Unexpected error creating PaymentIntent: {e}")
        return jsonify({'error': 'Payment initialization failed'}), 500

@app.errorhandler(429)
def ratelimit_handler(e):
    """Handle rate limit exceeded errors"""
    app.logger.warning(f"Rate limit exceeded from IP: {request.remote_addr}")
    return jsonify({
        'error': 'Zu viele Anfragen. Bitte warten Sie einen Moment und versuchen Sie es erneut.',
        'retry_after': getattr(e, 'retry_after', 60)
    }), 429

@app.route("/stripe/webhook", methods=["POST"])
@csrf.exempt
@limiter.limit("100 per minute") # Allow high webhook volume but prevent abuse
def stripe_webhook():
    """Handle Stripe webhook events with improved error handling"""
    
    event_type = None
    event_id = None
    
    try:
        payload = request.get_data()
        signature = request.headers.get('Stripe-Signature')
        webhook_secret = os.environ.get('STRIPE_WEBHOOK_SECRET')
        
        # Validate configuration
        if not webhook_secret:
            app.logger.error("STRIPE_WEBHOOK_SECRET not configured")
            return 'Webhook configuration error', 400
        
        if not signature:
            app.logger.warning("Webhook request missing Stripe-Signature header")
            return 'Missing signature', 400
        
        # Verify webhook signature
        try:
            event = StripeService.verify_webhook_signature(payload, signature, webhook_secret)
            event_type = event.get('type')
            event_id = event.get('id')
        except StripeError as e:
            app.logger.error(f"Webhook signature verification failed for event: {str(e)}")
            return 'Invalid signature', 400
        except ValueError as e:
            app.logger.error(f"Invalid webhook payload format: {str(e)}")
            return 'Invalid payload', 400
        
        # Log received event (safe data only)
        app.logger.info(f"Processing webhook: {event_type} (ID: {event_id})")
        
        # Handle the event with detailed error tracking
        try:
            success = StripeService.handle_webhook_event(event)
            
            if success:
                app.logger.info(f"Successfully processed webhook: {event_type} (ID: {event_id})")
                return 'OK', 200
            else:
                app.logger.error(f"Failed to process webhook: {event_type} (ID: {event_id}) - Business logic error")
                # Return 500 to trigger Stripe retry
                return 'Event processing failed', 500
                
        except Exception as processing_error:
            app.logger.error(f"Exception processing webhook {event_type} (ID: {event_id}): {str(processing_error)}")
            app.logger.error(f"Processing error details: {processing_error.__class__.__name__}")
            # Return 500 to trigger Stripe retry
            return 'Processing exception', 500
            
    except ImportError as e:
        app.logger.critical(f"Failed to import StripeService: {e}")
        return 'Service unavailable', 503
        
    except Exception as e:
        app.logger.error(f"Unexpected webhook handler error: {str(e)} (Type: {event_type}, ID: {event_id})")
        app.logger.error(f"Error class: {e.__class__.__name__}")
        # Return 500 to ensure Stripe retries the webhook
        return 'Internal server error', 500

@app.route("/checkout/erfolg")
def checkout_erfolg():
    """Success page after payment - displays existing PDFs generated by webhook.

    This page no longer generates PDFs or sends emails. All fulfillment is handled
    by the Stripe webhook. This page only loads and displays existing certificates.

    Access methods:
    1. donation_id URL parameter (from /api/donation/status redirect)
    2. session['current_donation_id'] (fallback)
    3. payment_intent URL parameter (Stripe redirect fallback for cached JS)

    Note: No Stripe API calls here - all data comes from database (set by webhook).
    """
    from models import PaymentTransaction

    donation_id = None
    found_via_payment_intent = False

    # Method 1: Direct donation_id parameter (from payment-status.js redirect)
    donation_id_param = request.args.get('donation_id')
    if donation_id_param and donation_id_param.isdigit():
        donation_id = int(donation_id_param)

    # Method 2: Fallback to session
    if not donation_id:
        donation_id = session.get('current_donation_id')

    # Method 3: Fallback via payment_intent (for cached JS that redirects with ?payment_intent=...)
    if not donation_id:
        payment_intent_param = request.args.get('payment_intent')
        if payment_intent_param:
            transaction = PaymentTransaction.query.filter_by(
                stripe_payment_intent_id=payment_intent_param
            ).first()
            if transaction:
                donation_id = transaction.donation_id
                found_via_payment_intent = True
                app.logger.info(f"Donation {donation_id} found via payment_intent fallback")
                # Restore session for future requests
                session['current_donation_id'] = donation_id
                session.modified = True

    # Validate donation_id exists
    if not donation_id:
        app.logger.warning("No donation_id found for success page")
        flash("Keine Spende gefunden. Bitte kontaktieren Sie uns bei Fragen.", "warning")
        return redirect(url_for("index"))

    # Security check: Donation must belong to current session (skip if found via payment_intent)
    current_donation_id = session.get('current_donation_id')
    completed_donations = session.get('completed_donations', [])

    if not found_via_payment_intent and donation_id != current_donation_id and donation_id not in completed_donations:
        app.logger.warning(
            f"Unauthorized success page access: requested={donation_id}, "
            f"current={current_donation_id}, completed={completed_donations}"
        )
        flash("Zugriff nicht autorisiert.", "error")
        return redirect(url_for("index"))

    # Load donation from database
    donation = Donation.query.get(donation_id)
    if not donation:
        app.logger.error(f"Donation {donation_id} not found in database")
        flash("Spende nicht gefunden.", "error")
        return redirect(url_for("index"))

    # Check if webhook has completed fulfillment (PDFs generated, email sent)
    if not donation.certificate_sent_at:
        # Webhook hasn't finished yet - redirect back to processing page
        app.logger.info(
            f"Donation {donation_id} certificate_sent_at is NULL, "
            f"redirecting back to processing page"
        )
        flash("Ihre Zahlung wird noch verarbeitet. Bitte warten Sie einen Moment.", "info")
        return redirect(url_for("checkout_verarbeitung"))

    # Clear cart and checkout data (donation is complete)
    session.pop('cart', None)
    session.pop('shared_donor_data', None)
    session.pop('payment_intent_id', None)
    session.pop('current_donation_id', None)
    session.pop('checkout_person_id', None)
    session.modified = True

    # Session-Reservierungen aufräumen (deterministic cleanup)
    try:
        cleared = VerseReservation.clear_for_session(session.sid)
        if cleared > 0:
            app.logger.info(f"Cleared {cleared} session reservations for session {session.sid[:8]}...")
    except Exception as e:
        app.logger.warning(f"Session reservation cleanup failed: {e}")

    # Background cleanup: expired reservations + orphaned pending donations
    try:
        expired_res = VerseReservation.cleanup_expired()
        orphaned_don = Donation.cleanup_orphaned_pending(max_age_hours=24)
        if expired_res > 0 or orphaned_don > 0:
            app.logger.info(f"Background cleanup: {expired_res} expired reservations, {orphaned_don} orphaned donations")
    except Exception as e:
        app.logger.warning(f"Background cleanup failed: {e}")

    # Load existing PDFs (generated by webhook) and prepare template context
    template_context = _prepare_existing_pdfs_context(donation, session.sid)

    app.logger.info(f"Rendering success page for donation {donation_id} with existing PDFs")
    return render_template("checkout-erfolg.html", **template_context)

def _prepare_existing_pdfs_context(donation, session_id):
    """Lädt existierende PDFs für eine Donation (Webhook hat bereits generiert).

    Diese Funktion wird aufgerufen wenn certificate_sent_at bereits gesetzt ist,
    d.h. der Webhook hat bereits PDFs generiert und E-Mail gesendet.
    Wir laden nur die existierenden Certificate-Records aus der DB.

    Args:
        donation: Donation-Objekt
        session_id: Session ID für PDF-Access-Kontrolle

    Returns:
        dict: Template-Context mit existierenden PDF-Links
    """
    # Lade existierende Certificates aus der DB
    existing_certs = Certificate.query.filter_by(donation_id=donation.id).all()

    certificate_links = []
    tax_receipt_links = []

    for cert in existing_certs:
        if cert.certificate_type in ('personal_certificate', 'sponsorship'):
            certificate_links.append({
                'donation_id': cert.donation_id,
                'download_url': cert.get_download_url(),
                'filename': cert.filename,
                'type': cert.certificate_type
            })
        elif cert.certificate_type == 'tax_receipt':
            tax_receipt_links.append({
                'donation_id': cert.donation_id,
                'download_url': cert.get_download_url(),
                'filename': cert.filename
            })

    # Verse-Referenzen sammeln
    verse_references = []
    for verse_assoc in donation.verse_associations:
        verse_references.append(verse_assoc.verse.german_reference)
    verse_reference = verse_references[0] if len(verse_references) == 1 else None

    # Setup PDF session for access control
    setup_pdf_session([donation.id], session_id)

    user_email = donation.person.email if donation and donation.person else 'support@peter-schoeffer-stiftung.de'

    app.logger.info(
        f"Loaded {len(certificate_links)} certificates and {len(tax_receipt_links)} tax receipts "
        f"for donation {donation.id} (existing PDFs from webhook)"
    )

    stats, _ = get_sponsoring_stats()

    return {
        'donation': donation,  # Für Analytics-Script im Template
        'user_email': user_email,
        'verse_reference': verse_reference,
        'verse_references': verse_references,
        'certificate_links': certificate_links,
        'tax_receipt_links': tax_receipt_links,
        'total_donations': 1,
        'pdfs_available': len(certificate_links) > 0 or len(tax_receipt_links) > 0,
        'pdfs_from_webhook': True,  # Flag für Template (optional)
        'total_sponsored': stats['sponsored_verses'],
        'total_amount': stats['total_amount'],
        'remaining_verses': stats['available_verses']
    }


def setup_pdf_session(donation_ids, session_id):
    """Bereitet Session für PDF-Downloads vor"""
    session['completed_donations'] = donation_ids
    session['session_id'] = session_id
    session['pdf_access_granted_at'] = datetime.utcnow().isoformat()
    session['pdf_access_expires_at'] = (datetime.utcnow() + timedelta(hours=24)).isoformat()
    session['pdfs_generated'] = True
    session.permanent = True

@app.route("/checkout/verarbeitung")
def checkout_verarbeitung():
    """Processing page for pending payments (especially SEPA)

    Frontend polls /api/donation/status/<donation_id> to check database status
    set by webhook. No direct Stripe polling from frontend anymore.
    """
    from models import PaymentTransaction

    # Method 1: Get donation_id from session (set during PaymentIntent creation)
    donation_id = session.get('current_donation_id')

    # Method 2: Fallback via payment_intent Query-Parameter (for cached JS/browser redirects)
    if not donation_id:
        payment_intent_param = request.args.get('payment_intent')
        if payment_intent_param:
            transaction = PaymentTransaction.query.filter_by(
                stripe_payment_intent_id=payment_intent_param
            ).first()
            if transaction:
                donation_id = transaction.donation_id
                # Restore session for future polls
                session['current_donation_id'] = donation_id
                session.modified = True
                app.logger.info(f"Session restored via payment_intent in verarbeitung: {donation_id}")

    if not donation_id:
        flash("Kein gültiger Zahlungsvorgang gefunden.", "error")
        return redirect(url_for("checkout_zahlung"))

    # Get donation details from database for display
    donation = Donation.query.get(donation_id)
    if not donation:
        flash("Spende nicht gefunden.", "error")
        return redirect(url_for("index"))

    # Use actual donation data for display (more robust than session cart)
    verse_count = donation.verse_count or 1
    total_amount = float(donation.total_amount)

    return render_template("checkout-verarbeitung.html",
                         donation_id=donation_id,
                         verse_count=verse_count,
                         total_amount=total_amount)

@app.route("/api/donation/status/<int:donation_id>")
@csrf.exempt  # GET requests for status checking don't need CSRF protection
@limiter.limit("30 per minute")  # Allow frequent status checks but prevent abuse
def api_donation_status(donation_id):
    """
    API endpoint to check donation status from database.

    This endpoint is polled by the frontend during payment processing.
    It checks the database status (set by webhooks) rather than Stripe directly.

    Security: Only returns status for donations belonging to current session.

    Returns:
        - status: Current payment_status (pending, processing, completed, failed, disputed)
        - pdfs_ready: Boolean - True when certificate_sent_at is set
        - redirect_url: URL to redirect to when pdfs_ready=True
        - error_redirect_url: URL to redirect to on failure
    """
    try:
        # Security check: Donation must belong to current session
        current_donation_id = session.get('current_donation_id')
        completed_donations = session.get('completed_donations', [])

        if donation_id != current_donation_id and donation_id not in completed_donations:
            app.logger.warning(
                f"Unauthorized donation status check: requested={donation_id}, "
                f"current={current_donation_id}, completed={completed_donations}"
            )
            return jsonify({'error': 'Unauthorized'}), 403

        # Load donation from database
        donation = Donation.query.get(donation_id)
        if not donation:
            app.logger.error(f"Donation {donation_id} not found in database")
            return jsonify({'error': 'Donation not found'}), 404

        # Determine if PDFs are ready (webhook has completed fulfillment)
        pdfs_ready = donation.certificate_sent_at is not None

        # Build response based on status
        response_data = {
            'success': True,
            'donation_id': donation_id,
            'status': donation.payment_status,
            'pdfs_ready': pdfs_ready
        }

        # Add redirect URLs based on status
        if donation.payment_status in ('failed', 'disputed'):
            # Payment failed - redirect to error page
            response_data['error_redirect_url'] = url_for(
                'checkout_fehler',
                reason='payment_failed',
                _external=False
            )
        elif pdfs_ready:
            # PDFs ready - redirect to success page
            response_data['redirect_url'] = url_for(
                'checkout_erfolg',
                donation_id=donation_id,
                _external=False
            )
        # else: still processing - frontend continues polling

        return jsonify(response_data)

    except Exception as e:
        app.logger.error(f"Error checking donation status for {donation_id}: {e}")
        return jsonify({'error': 'Internal server error'}), 500


# ==========================================

# ==========================================
# NEW CHECKOUT FLOW API ROUTES
# ==========================================

@app.route("/api/cart/count", methods=["GET"])
@csrf.exempt  # GET requests don't need CSRF protection
@limiter.limit("120 per minute")
def api_cart_count():
    """Get cart item count for badge display"""
    try:
        # Handle corrupted session data gracefully
        handle_corrupted_session()
        
        cart_count = len(session.get('cart', []))
        
        return jsonify({
            'success': True,
            'count': cart_count
        })
        
    except Exception as e:
        app.logger.error(f"Error getting cart count: {e}")
        return jsonify({
            'success': False,
            'count': 0
        })

@app.route("/api/cart/add", methods=["POST"])
@limiter.limit("60 per minute")
def api_cart_add():
    """Add item to cart with donation details"""
    try:
        data = request.get_json()
        if not data:
            return jsonify({'success': False, 'error': 'Keine Daten erhalten'}), 400
        
        # Validate input
        verse_id = data.get('verse_id')
        donation_details = data.get('donation_details', {})
        
        if not verse_id:
            return jsonify({'success': False, 'error': 'Ungültige Anfrage'}), 400
        
        # Check verse availability
        verse = Verse.query.get(verse_id)
        if not verse:
            return jsonify({'success': False, 'error': 'Vers nicht gefunden'}), 404
        
        if verse.is_sponsored:
            return jsonify({'success': False, 'error': 'Vers bereits gesponsert'}), 400

        if verse.is_translated:
            return jsonify({
                'success': False,
                'error': get_publication_notice(verse.book)
            }), 400
        
        # Check if verse is reserved by someone else
        existing_reservation = VerseReservation.get_active_for_verse(
            verse.id, 
            exclude_session_id=session.sid
        )
        
        if existing_reservation:
            return jsonify({'success': False, 'error': 'Dieser Vers ist derzeit von einer anderen Person reserviert. Bitte wählen Sie einen anderen Vers oder versuchen Sie es später noch einmal.'}), 400
        
        # Initialize cart if needed and handle corruption
        handle_corrupted_session()
        
        # Check cart size limit
        if len(session['cart']) >= 20:
            return jsonify({
                'success': False, 
                'error': 'Maximale Anzahl Verse (20) erreicht'
            }), 400
        
        # Check for duplicate verses in cart
        if any(item['verse_id'] == verse_id for item in session['cart']):
            return jsonify({'success': False, 'error': 'Vers bereits im Korb'}), 400
        
        # Create/Update reservation for this verse
        try:
            reservation = VerseReservation.create_or_update(
                verse_id=verse.id,
                session_id=session.sid,
                minutes=60  # Extended reservation for cart items
            )
        except Exception as e:
            app.logger.error(f"Failed to create reservation: {e}")
            return jsonify({'success': False, 'error': 'Reservierung fehlgeschlagen'}), 500
        
        # Add to cart with simplified structure for individual donations
        cart_item = {
            'verse_id': verse_id,
            'donor_data': donation_details,  # Use donor_data for compatibility with validate_cart_item
            'reservation_id': reservation.id,
            'amount': 100.00,
            'currency': 'EUR',
            'added_at': datetime.utcnow().isoformat()
        }
        
        session['cart'].append(cart_item)
        session.modified = True
        
        return jsonify({
            'success': True, 
            'cart_count': len(session['cart']),
            'item': {
                'verse_reference': verse.reference,
                'amount': 100.00
            }
        })
        
    except Exception as e:
        app.logger.error(f"API cart add error: {e}")
        return jsonify({'success': False, 'error': 'Interner Serverfehler'}), 500

@app.route("/checkout/spendendaten", methods=["GET", "POST"])
@limiter.limit("30 per minute")
def checkout_spendendaten():
    """Unified data collection after cart"""
    
    # Check cart exists
    if 'cart' not in session or not session['cart']:
        flash("Ihr Spendenkorb ist leer.", "warning")
        return redirect(url_for("vers_auswaehlen"))
    
    cart_items = []
    
    # Load cart data - simplified structure
    for item in session['cart']:
        verse = Verse.query.get(item['verse_id'])
        if verse:
            cart_items.append({
                'verse': verse,
                'donor_data': item.get('donor_data', {})
            })
    
    total_amount = len(cart_items) * 100
    
    
    if request.method == "POST":
        email = request.form.get('email', '').strip().lower()
        
        if not email or '@' not in email:
            flash("Bitte geben Sie eine gültige E-Mail-Adresse ein.", "danger")
            return render_template("checkout-spendendaten.html",
                                 cart_items=cart_items,
                                 total_amount=total_amount,
                                 form_data=request.form)

        # ========================================================================
        # COUNTRY HANDLING
        # ========================================================================

        # Country aus Form holen (Dropdown liefert ISO-Code oder Default 'DE')
        country = request.form.get('country', 'DE').strip().upper()

        # Validierung: Muss 2-Buchstaben ISO-Code sein
        if not country or len(country) != 2 or not country.isalpha():
            flash("Bitte wählen Sie ein Land aus der Liste.", "danger")
            return render_template("checkout-spendendaten.html",
                                 cart_items=cart_items,
                                 total_amount=total_amount,
                                 form_data=request.form)

        wants_receipt = request.form.get('wantsReceipt') == 'on'
        newsletter_consent = request.form.get('newsletter') == 'on'

        # Validate receipt data if requested
        person_data = {
            'email': email,
            'newsletter_consent': newsletter_consent,
            'country': country
        }
        if wants_receipt:
            required_fields = ['salutation', 'firstName', 'lastName', 'street', 'houseNumber', 'postalCode', 'city']
            missing_fields = []
            
            for field in required_fields:
                value = request.form.get(field, '').strip()
                if not value:
                    missing_fields.append(field)
                else:
                    # Map form fields to person model fields
                    field_mapping = {
                        'firstName': 'first_name',
                        'lastName': 'last_name',
                        'houseNumber': 'house_number',
                        'postalCode': 'postal_code'
                    }
                    person_field = field_mapping.get(field, field)
                    person_data[person_field] = value
            
            if missing_fields:
                flash("Bitte füllen Sie alle Pflichtfelder für die Spendenbescheinigung aus.", "danger")
                return render_template("checkout-spendendaten.html",
                                     cart_items=cart_items,
                                     total_amount=total_amount,
                                     form_data=request.form)
        
        # Privacy consent validation
        privacy_consent = request.form.get('privacy') == 'on'
        if not privacy_consent:
            flash("Bitte akzeptieren Sie die Datenschutzerklärung.", "danger")
            return render_template("checkout-spendendaten.html",
                                 cart_items=cart_items,
                                 total_amount=total_amount,
                                 form_data=request.form)
        
        # Note: privacy_consent and wants_receipt are donation-specific, not person-specific
        
        # Handle salutation: "Ohne" becomes None/NULL in database
        salutation_value = request.form.get('salutation')
        if salutation_value == 'Ohne':
            salutation_value = None
        person_data['salutation'] = salutation_value
        
        
        # Create or find person
        person = Person.find_or_create(**person_data)
        
        
        db.session.commit()
        
        
        # Store person in session for payment
        session['checkout_person_id'] = person.id
        session['wants_receipt'] = wants_receipt
        session.modified = True
        
        return redirect(url_for('checkout_zahlung'))
    
    return render_template("checkout-spendendaten.html",
                         cart_items=cart_items,
                         total_amount=total_amount,
                         form_data={})



# ==========================================
# ERROR HANDLERS
# ==========================================

@app.errorhandler(404)
def not_found(e):
    """Handle 404 errors"""
    return render_template("404.html"), 404

@app.errorhandler(500)
def internal_error(e):
    """Handle 500 errors"""
    return render_template("500.html"), 500

# ==========================================
# PLACEHOLDER ROUTES (for completeness)
# ==========================================

@app.route("/cookies")
def cookies():
    """Cookie policy page"""
    flash("Die Cookie-Richtlinie finden Sie in der Datenschutzerklärung.", "info")
    return redirect(url_for("datenschutz"))

# ==========================================
# HEALTH CHECK ENDPOINTS
# ==========================================

@app.route("/health")
def health_check():
    """Health check endpoint for Docker and load balancers"""
    try:
        # Test database connection
        db.session.execute(text('SELECT 1'))
        
        return {
            'status': 'healthy',
            'timestamp': datetime.utcnow().isoformat(),
            'database': 'connected',
            'environment': app.config.get('ENV', 'development')
        }, 200
    except Exception as e:
        return {
            'status': 'unhealthy', 
            'error': str(e),
            'timestamp': datetime.utcnow().isoformat()
        }, 503

@app.route("/ping")
def ping():
    """Simple ping endpoint"""
    return {'status': 'pong'}, 200

# E-Mail Test Endpoints (Development only)
@app.route("/api/email/test")
@csrf.exempt  # GET requests don't need CSRF protection
@limiter.limit("3 per minute")
def test_email():
    """Test email functionality"""
    try:
        test_email_address = request.args.get('email', 'ue.probst@gmail.com')
        
        if email_service.send_test_email(test_email_address):
            return jsonify({
                'status': 'success',
                'message': f'Test email sent to {test_email_address}',
                'provider': email_service.provider.__class__.__name__
            })
        else:
            return jsonify({
                'status': 'error',
                'message': 'Failed to send test email'
            }), 500
            
    except Exception as e:
        app.logger.error(f"Email test failed: {e}")
        return jsonify({
            'status': 'error',
            'message': str(e)
        }), 500

@app.route("/api/email/connection-test")
@csrf.exempt  # GET requests don't need CSRF protection
@limiter.limit("5 per minute") 
def test_email_connection():
    """Test email provider connection"""
    try:
        connection_ok = email_service.test_connection()
        provider_name = email_service.provider.__class__.__name__
        
        return jsonify({
            'status': 'success' if connection_ok else 'error',
            'provider': provider_name,
            'connection': 'OK' if connection_ok else 'FAILED',
            'timestamp': datetime.now().isoformat()
        })
        
    except Exception as e:
        app.logger.error(f"Connection test failed: {e}")
        return jsonify({
            'status': 'error',
            'message': str(e)
        }), 500

@app.route("/api/email/provider-switch", methods=['POST'])
@limiter.limit("2 per minute")
def switch_email_provider():
    """Switch email provider (for testing)"""
    try:
        new_provider = request.json.get('provider', '').lower()
        
        if new_provider not in ['gmail', 'mailgun']:
            return jsonify({
                'status': 'error',
                'message': 'Invalid provider. Use gmail or mailgun.'
            }), 400
        
        # Update environment and reinitialize
        os.environ['EMAIL_PROVIDER'] = new_provider
        email_service.init_app(current_app)
        
        return jsonify({
            'status': 'success',
            'message': f'Switched to {new_provider} provider',
            'provider': email_service.provider.__class__.__name__
        })
        
    except Exception as e:
        app.logger.error(f"Provider switch failed: {e}")
        return jsonify({
            'status': 'error',
            'message': str(e)
        }), 500

# Campaign URL redirect (catch-all, must be registered LAST)
@app.route("/<slug>")
def campaign_redirect(slug):
    """Redirect short campaign URLs to full UTM URLs."""
    campaign = CampaignUrl.query.filter_by(
        slug=slug, url_type='offline', is_active=True
    ).first()
    if not campaign:
        abort(404)
    from sqlalchemy import update
    db.session.execute(
        update(CampaignUrl).where(CampaignUrl.id == campaign.id)
        .values(click_count=CampaignUrl.click_count + 1)
    )
    db.session.commit()
    return redirect(campaign.full_url, code=302)


if __name__ == "__main__":
    # Run in debug mode for development
    port = int(os.environ.get("FLASK_RUN_PORT", 5001))
    app.run(debug=True, host="0.0.0.0", port=port)