import asyncio
import sqlite3
import os
import re
import time
from datetime import datetime, timedelta
from typing import List, Optional
import logging
from flask import Flask, render_template_string
import threading
import requests
import subprocess
import sys

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, Bot
from telegram.ext import Application, CommandHandler, MessageHandler, CallbackQueryHandler, filters, ContextTypes
import textdistance

# Configure logging
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO)
logger = logging.getLogger(__name__)

# Status reporting configuration
STATUS_REPORT_INTERVAL = 12 * 60 * 60  # 12 hours in seconds
last_status_report = time.time()
start_time = time.time()

# Health monitoring configuration
PING_INTERVAL = 2  # seconds
last_ping_time = time.time()
bot_is_healthy = True
flask_port = None

# Bot configuration
BOT_TOKEN = os.getenv('BOT_TOKEN', 'YOUR_BOT_TOKEN_HERE')
ADMIN_IDS = [
    int(x) for x in os.getenv('ADMIN_IDS', '').split(',') if x.strip()
]
OWNER_ID = int(os.getenv('OWNER_ID', '0')) if os.getenv('OWNER_ID') else None
DATABASE_PATH = 'movies.db'
MOVIES_PER_PAGE = 10
AUTO_DELETE_MINUTES = 25


class MovieBot:

    def __init__(self):
        self.db_path = DATABASE_PATH
        self.init_database()
        self.sent_files = {}  # Track sent files for auto-deletion

    def init_database(self):
        """Initialize SQLite database"""
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS movies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                file_id TEXT NOT NULL UNIQUE,
                file_name TEXT,
                file_size INTEGER,
                added_by INTEGER,
                added_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(title, file_id)
            )
        ''')

        # Create indexes for better search performance
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_movies_title ON movies(title)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_movies_file_id ON movies(file_id)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_movies_added_date ON movies(added_date)')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS admins (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                added_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')

        # Create table for protected groups/channels
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS protected_groups (
                chat_id INTEGER PRIMARY KEY,
                chat_title TEXT,
                chat_type TEXT,
                added_by INTEGER,
                added_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')

        cursor.execute('CREATE INDEX IF NOT EXISTS idx_protected_groups_chat_id ON protected_groups(chat_id)')

        conn.commit()
        conn.close()

    def clean_movie_title(self, title: str) -> str:
        """Clean movie title by removing unwanted text and converting links to normal names"""
        # Remove "powered by" statements
        title = re.sub(r'powered by.*', '', title, flags=re.IGNORECASE)
        title = re.sub(r'@.*', '', title)

        # Convert links to normal names
        title = re.sub(r'https?://[^\s]+', '', title)
        title = re.sub(r'www\.[^\s]+', '', title)

        # Remove special characters and clean up
        title = re.sub(r'[^\w\s\-\.]', ' ', title)
        title = re.sub(r'\s+', ' ', title).strip()

        # Add "powered by Extra Movies"
        if title and not title.lower().endswith('powered by extra movies'):
            title += " - Powered by Extra Movies"

        return title

    def add_movie(self,
                  title: str,
                  file_id: str,
                  file_name: str = None,
                  file_size: int = None,
                  added_by: int = None) -> bool:
        """Add movie to database"""
        try:
            cleaned_title = self.clean_movie_title(title)
            conn = sqlite3.connect(self.db_path)
            cursor = conn.cursor()

            # Check if movie already exists
            cursor.execute('SELECT id FROM movies WHERE file_id = ?',
                           (file_id, ))
            existing = cursor.fetchone()

            if existing:
                logger.info(f"Movie already exists with file_id: {file_id}")
                conn.close()
                return False

            cursor.execute(
                '''
                INSERT INTO movies 
                (title, file_id, file_name, file_size, added_by)
                VALUES (?, ?, ?, ?, ?)
            ''', (cleaned_title, file_id, file_name, file_size, added_by))

            rows_affected = cursor.rowcount
            conn.commit()
            conn.close()

            if rows_affected > 0:
                logger.info(
                    f"Successfully saved movie: {cleaned_title[:50]}...")
                return True
            else:
                logger.warning(
                    f"Failed to save movie: {cleaned_title[:50]}...")
                return False

        except Exception as e:
            logger.error(f"Error adding movie '{title[:30]}...': {e}")
            return False

    def search_movies(self, query: str, page: int = 1) -> tuple:
        """Search movies with fuzzy matching and pagination"""
        try:
            conn = sqlite3.connect(self.db_path)
            cursor = conn.cursor()

            cursor.execute('SELECT title, file_id, id FROM movies')
            all_movies = cursor.fetchall()
            conn.close()

            if not query.strip():
                matched_movies = all_movies
            else:
                # Fuzzy search with textdistance
                matched_movies = []
                query_lower = query.lower()

                for title, file_id, movie_id in all_movies:
                    title_lower = title.lower()
                    # Check for exact substring match first
                    if query_lower in title_lower:
                        matched_movies.append((title, file_id, movie_id, 1.0))
                    else:
                        # Use fuzzy matching
                        similarity = textdistance.jaro_winkler(
                            query_lower, title_lower)
                        if similarity > 0.6:  # Threshold for similarity
                            matched_movies.append(
                                (title, file_id, movie_id, similarity))

                # Sort by similarity score
                matched_movies.sort(key=lambda x: x[3], reverse=True)
                matched_movies = [
                    (title, file_id, movie_id)
                    for title, file_id, movie_id, _ in matched_movies
                ]

            # Pagination
            total_movies = len(matched_movies)
            total_pages = (total_movies + MOVIES_PER_PAGE -
                           1) // MOVIES_PER_PAGE
            start_idx = (page - 1) * MOVIES_PER_PAGE
            end_idx = start_idx + MOVIES_PER_PAGE
            page_movies = matched_movies[start_idx:end_idx]

            return page_movies, total_pages, total_movies

        except Exception as e:
            logger.error(f"Error searching movies: {e}")
            return [], 0, 0

    def is_potential_owner(self, user_id: int) -> bool:
        """Check if user could be the owner (when OWNER_ID is not set)"""
        return not OWNER_ID

    def is_owner(self, user_id: int) -> bool:
        """Check if user is the bot owner"""
        return OWNER_ID and user_id == OWNER_ID

    def is_admin(self, user_id: int) -> bool:
        """Check if user is admin"""
        # Owner is automatically an admin
        if self.is_owner(user_id):
            return True

        if user_id in ADMIN_IDS:
            return True

        try:
            conn = sqlite3.connect(self.db_path)
            cursor = conn.cursor()
            cursor.execute('SELECT 1 FROM admins WHERE user_id = ?',
                           (user_id, ))
            result = cursor.fetchone()
            conn.close()
            return result is not None
        except:
            return False

    def get_user_role(self, user_id: int) -> str:
        """Get user role for identification"""
        if self.is_owner(user_id):
            return "👑 Owner"
        elif self.is_admin(user_id):
            return "🛡️ Admin"
        else:
            return "👤 User"

    def add_admin(self, user_id: int, username: str = None) -> bool:
        """Add admin to database"""
        try:
            conn = sqlite3.connect(self.db_path)
            cursor = conn.cursor()
            cursor.execute(
                '''
                INSERT OR IGNORE INTO admins (user_id, username)
                VALUES (?, ?)
            ''', (user_id, username))
            conn.commit()
            conn.close()
            return cursor.rowcount > 0
        except Exception as e:
            logger.error(f"Error adding admin: {e}")
            return False

    def add_protected_group(self, chat_id: int, chat_title: str, chat_type: str, added_by: int) -> bool:
        """Add group/channel to protected list"""
        try:
            conn = sqlite3.connect(self.db_path)
            cursor = conn.cursor()
            cursor.execute(
                '''
                INSERT OR IGNORE INTO protected_groups (chat_id, chat_title, chat_type, added_by)
                VALUES (?, ?, ?, ?)
            ''', (chat_id, chat_title, chat_type, added_by))
            conn.commit()
            conn.close()
            return cursor.rowcount > 0
        except Exception as e:
            logger.error(f"Error adding protected group: {e}")
            return False

    def is_protected_group(self, chat_id: int) -> bool:
        """Check if group/channel is protected"""
        try:
            conn = sqlite3.connect(self.db_path)
            cursor = conn.cursor()
            cursor.execute('SELECT 1 FROM protected_groups WHERE chat_id = ?', (chat_id,))
            result = cursor.fetchone()
            conn.close()
            return result is not None
        except Exception as e:
            logger.error(f"Error checking protected group: {e}")
            return False


movie_bot = MovieBot()


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Start command handler"""
    user_role = movie_bot.get_user_role(update.effective_user.id)
    user_id = update.effective_user.id

    # Special message for owner
    owner_setup_text = ""
    if not OWNER_ID and movie_bot.is_potential_owner(user_id):
        owner_setup_text = f"""
🚨 **OWNER SETUP REQUIRED** 🚨
Set your user ID ({user_id}) as OWNER_ID in Replit Secrets to get full bot control!

Go to Secrets → Add:
• Key: `OWNER_ID`
• Value: `{user_id}`

"""

    welcome_text = f"""
🎬 Welcome to Extra Movies Bot! 🎬

{owner_setup_text}**Your Status:** {user_role}
**User ID:** `{update.effective_user.id}`

Features:
• Forward movies from channels to save them
• Search movies with intelligent spell correction
• Stream movies directly in chat
• Auto-delete after 25 minutes for privacy
• 🔄 Auto-restart on crashes (self-monitoring)

Commands:
/search <movie_name> - Search for movies
/makeadmin <user_id> - Make someone admin (admin/owner only)
/stats - Show bot statistics (admin/owner only)
/owner - Owner commands (owner only)
/help - Show this help message

Just forward a movie file to save it, or search to find movies!
    """
    await update.message.reply_text(welcome_text, parse_mode='Markdown')


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Help command handler"""
    user_role = movie_bot.get_user_role(update.effective_user.id)

    help_text = f"""
🎬 Extra Movies Bot Help 🎬

**Your Status:** {user_role}

**For Users:**
• Forward movie files to save them automatically
• Use /search <movie_name> to find movies
• Click on movie names to stream them
• Works in groups and private chat

**For Admins/Owner:**
• Forward movies to add them to database
• Use /makeadmin <user_id> to add new admins
• Use /stats to view bot statistics
• All admin powers work in groups too

**Owner Privileges:**
• Full access to all bot functions
• Can view detailed bot statistics
• Automatic admin privileges
• Full database access

**Features:**
• Auto spell correction
• Pagination (10 movies per page)
• Auto-delete after 25 minutes
• Streaming support
• Group and private chat support

Bot powered by Extra Movies 🚀
    """
    await update.message.reply_text(help_text)


async def owner_commands(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Owner-only commands"""
    if not movie_bot.is_owner(update.effective_user.id):
        await update.message.reply_text(
            "❌ This command is only for the bot owner.")
        return

    owner_text = f"""
👑 **OWNER CONTROL PANEL** 👑

**Your Details:**
👑 **Owner ID:** `{update.effective_user.id}`
🤖 **Bot Status:** Online and Running
🔧 **Admin Count:** {len(ADMIN_IDS)} configured admins

**Owner Commands:**
/stats - View detailed bot statistics
/makeadmin <user_id> - Add new admin
/owner - Show this panel

**Database Controls:**
• Forward any media file to save as movie
• All forwarded movies are saved automatically
• You have full admin privileges

**Environment Variables:**
• BOT_TOKEN: ✅ Configured
• OWNER_ID: ✅ Set to `{OWNER_ID}`
• ADMIN_IDS: {'✅ Configured' if ADMIN_IDS else '⚠️ Not set'}

🚀 **Bot is fully operational under your control!**
    """
    await update.message.reply_text(owner_text, parse_mode='Markdown')


async def stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show bot statistics (owner/admin only)"""
    if not movie_bot.is_admin(update.effective_user.id):
        await update.message.reply_text(
            "❌ You don't have permission to use this command.")
        return

    try:
        conn = sqlite3.connect(movie_bot.db_path)
        cursor = conn.cursor()

        # Get total movies count
        cursor.execute('SELECT COUNT(*) FROM movies')
        total_movies = cursor.fetchone()[0]

        # Get total admins count
        cursor.execute('SELECT COUNT(*) FROM admins')
        total_admins = cursor.fetchone()[0]

        # Get movies added today
        cursor.execute('''
            SELECT COUNT(*) FROM movies 
            WHERE DATE(added_date) = DATE('now')
        ''')
        movies_today = cursor.fetchone()[0]

        # Get recent movies (last 5)
        cursor.execute('''
            SELECT title, added_date 
            FROM movies 
            ORDER BY added_date DESC 
            LIMIT 5
        ''')
        recent_movies = cursor.fetchall()

        conn.close()

        user_role = movie_bot.get_user_role(update.effective_user.id)

        stats_text = f"""
📊 **BOT STATISTICS** 📊

**Your Status:** {user_role}
**Requesting User:** `{update.effective_user.id}`

**Database Stats:**
🎬 **Total Movies:** {total_movies}
👥 **Total Admins:** {total_admins}
📅 **Movies Added Today:** {movies_today}
📁 **Sent Files Tracking:** {len(movie_bot.sent_files)}

**Recent Movies:**
        """

        for i, (title, date) in enumerate(recent_movies, 1):
            clean_title = title.replace(' - Powered by Extra Movies', '')[:50]
            stats_text += f"\n{i}. {clean_title}..."

        if movie_bot.is_owner(update.effective_user.id):
            stats_text += f"""

**Owner Info:**
👑 **Owner ID:** `{OWNER_ID}`
🔧 **Admin IDs:** `{', '.join(map(str, ADMIN_IDS)) if ADMIN_IDS else 'None'}`
🤖 **Bot Token:** `{BOT_TOKEN[:20]}...`
⚡ **Auto-Delete:** {AUTO_DELETE_MINUTES} minutes
        """

        await update.message.reply_text(stats_text, parse_mode='Markdown')

    except Exception as e:
        logger.error(f"Error getting stats: {e}")
        await update.message.reply_text("❌ Error retrieving statistics.")


async def make_admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Make admin command"""
    if not movie_bot.is_admin(update.effective_user.id):
        await update.message.reply_text(
            "❌ You don't have permission to use this command.")
        return

    if not context.args:
        await update.message.reply_text("Usage: /makeadmin <user_id>")
        return

    try:
        user_id = int(context.args[0])
        user_role = movie_bot.get_user_role(update.effective_user.id)

        if movie_bot.add_admin(user_id):
            await update.message.reply_text(
                f"✅ User {user_id} has been made an admin by {user_role}!")
        else:
            await update.message.reply_text(
                f"User {user_id} is already an admin.")
    except ValueError:
        await update.message.reply_text(
            "❌ Invalid user ID. Please provide a numeric user ID.")


async def handle_forwarded_message(update: Update,
                                   context: ContextTypes.DEFAULT_TYPE):
    """Handle forwarded movies and direct media sharing"""
    message = update.message
    
    # Only allow saving in private chats or by admins
    if update.effective_chat.type != 'private' and not movie_bot.is_admin(update.effective_user.id):
        logger.info(f"User {update.effective_user.id} trying to save in {update.effective_chat.type}, not admin")
        return
    
    # In private chat, allow both owner and admin to save, in groups only admin
    if update.effective_chat.type == 'private':
        if not (movie_bot.is_admin(update.effective_user.id) or movie_bot.is_owner(update.effective_user.id)):
            logger.info(f"User {update.effective_user.id} is not admin/owner, skipping save in private")
            await message.reply_text("❌ Only admins and owner can save movies.")
            return
    else:
        if not movie_bot.is_admin(update.effective_user.id):
            logger.info(f"User {update.effective_user.id} is not admin, skipping save in group")
            return

    # Check if message contains any type of media file
    file_obj = None
    media_type = ""

    if message.video:
        file_obj = message.video
        media_type = "Video"
    elif message.document:
        file_obj = message.document
        media_type = "Document"
    elif message.audio:
        file_obj = message.audio
        media_type = "Audio"
    elif message.animation:
        file_obj = message.animation
        media_type = "Animation"

    if file_obj:
        logger.info(
            f"Processing {media_type} file: {file_obj.file_name or 'No filename'}"
        )

        # Get title from caption or file name
        title = ""
        if message.caption:
            title = message.caption
        elif file_obj.file_name:
            title = file_obj.file_name
        else:
            title = f"Movie_{file_obj.file_id[:10]}"

        # Save to database
        logger.info(f"Attempting to save movie: {title[:50]}...")
        save_result = movie_bot.add_movie(title=title,
                                          file_id=file_obj.file_id,
                                          file_name=file_obj.file_name,
                                          file_size=file_obj.file_size,
                                          added_by=update.effective_user.id)

        if save_result:
            cleaned_title = movie_bot.clean_movie_title(title)

            # Get movie ID for detailed info
            conn = sqlite3.connect(movie_bot.db_path)
            cursor = conn.cursor()
            cursor.execute(
                'SELECT id FROM movies WHERE file_id = ? ORDER BY id DESC LIMIT 1',
                (file_obj.file_id, ))
            movie_result = cursor.fetchone()
            movie_id = movie_result[0] if movie_result else "Unknown"
            conn.close()

            # Format file size
            file_size_mb = file_obj.file_size / (
                1024 * 1024) if file_obj.file_size else 0
            file_size_str = f"{file_size_mb:.2f} MB" if file_size_mb > 0 else "Unknown"

            # Get file type
            file_type = "Video" if message.video else "Document"

            # Get admin username and role
            admin_username = update.effective_user.username or update.effective_user.first_name or "Unknown Admin"
            user_role = movie_bot.get_user_role(update.effective_user.id)

            # Create detailed notification message
            notification_text = f"""
🎬 **NEW MOVIE SAVED TO DATABASE** 📁

**Movie Details:**
🎭 **Title:** {cleaned_title}
🆔 **Movie ID:** #{movie_id}
📄 **File Name:** {file_obj.file_name or 'Unknown'}
📏 **File Size:** {file_size_str}
🎥 **File Type:** {file_type}
🔗 **File ID:** `{file_obj.file_id}`

**Added By:**
{user_role} **@{admin_username}** (ID: {update.effective_user.id})
📅 **Date Added:** {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}

✅ **Status:** Successfully saved to database
🔍 **Search Ready:** Users can now find this movie by searching

**Quick Actions:**
• Search: `/search {title.split(' - Powered by Extra Movies')[0] if ' - Powered by Extra Movies' in title else title}`
• Get Movie: Use Movie ID #{movie_id}

💾 **Database Updated Successfully!**
            """

            # Send to group/channel if available
            await message.reply_text(f"✅ Movie saved: {cleaned_title}")

            # Send detailed notification to admin in private chat
            try:
                # Remove parse_mode to avoid markdown parsing errors
                await context.bot.send_message(
                    chat_id=update.effective_user.id,
                    text=notification_text,
                    parse_mode=None)  # Use plain text
            except Exception as e:
                logger.warning(
                    f"Could not send private message to admin {update.effective_user.id}: {e}"
                )

        else:
            await message.reply_text(
                "❌ Movie already exists or failed to save.")
    else:
        # No media file found
        if update.effective_chat.type == 'private' and (movie_bot.is_admin(update.effective_user.id) or movie_bot.is_owner(update.effective_user.id)):
            await message.reply_text(
                "❌ Please send a video, document, audio, or animation file to save as a movie.")


async def search_movies(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Search movies command"""
    if not context.args:
        await update.message.reply_text(
            "Usage: /search <movie_name>\nExample: /search avengers")
        return

    query = ' '.join(context.args)
    chat_type = update.effective_chat.type

    # Search movies
    movies, total_pages, total_count = movie_bot.search_movies(query, page=1)

    if not movies:
        await update.message.reply_text(f"❌ No movies found for '{query}'")
        return

    # Create keyboard
    keyboard = []
    for title, file_id, movie_id in movies:
        callback_data = f"movie_{movie_id}_{update.effective_user.id}"

        # In groups, create direct URL buttons to private chat
        if chat_type in ['group', 'supergroup']:
            bot_username = context.bot.username
            keyboard.append([
                InlineKeyboardButton(
                    title, 
                    url=f"https://t.me/{bot_username}?start=getmovie_{movie_id}"
                )
            ])
        else:
            # In private chat, use callback data
            keyboard.append(
                [InlineKeyboardButton(title, callback_data=callback_data)])

    # Add navigation buttons
    nav_buttons = []
    if total_pages > 1:
        if total_pages > 1:
            nav_buttons.append(
                InlineKeyboardButton(
                    "Next ➡️",
                    callback_data=f"page_2_{query}_{update.effective_user.id}")
            )

    # Add "Send All" button for current page
    if chat_type in ['group', 'supergroup']:
        # In groups, create URL button to redirect to private chat
        bot_username = context.bot.username
        nav_buttons.append(
            InlineKeyboardButton(
                "📤 Send All (This Page)",
                url=f"https://t.me/{bot_username}?start=sendall_{query}_1"
            ))
    else:
        # In private chat, use callback data
        nav_buttons.append(
            InlineKeyboardButton(
                "📤 Send All (This Page)",
                callback_data=f"sendall_1_{query}_{update.effective_user.id}"))

    if nav_buttons:
        keyboard.append(nav_buttons)

    reply_markup = InlineKeyboardMarkup(keyboard)

    result_text = f"🎬 Found {total_count} movies for '{query}'\nPage 1/{total_pages}"
    if chat_type in ['group', 'supergroup']:
        result_text += "\n\n👆 Click on a movie to get it in private chat"

    await update.message.reply_text(result_text, reply_markup=reply_markup)


async def button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle button callbacks"""
    query = update.callback_query
    await query.answer()

    data = query.data
    user_id = update.effective_user.id

    # Handle movie selection
    if data.startswith('movie_'):
        parts = data.split('_')
        movie_id = int(parts[1])
        requesting_user = int(parts[2])

        if user_id != requesting_user:
            await query.answer("❌ This button is not for you!",
                               show_alert=True)
            return

        await send_movie_file(query, movie_id, context)

    # Handle redirect to private chat
    elif data.startswith('redirect_'):
        parts = data.split('_')
        movie_id = int(parts[1])
        requesting_user = int(parts[2])

        if user_id != requesting_user:
            await query.answer("❌ This button is not for you!",
                               show_alert=True)
            return

        bot_username = context.bot.username
        await query.edit_message_text(
            f"👆 Click the button below to get the movie in private chat",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton(
                    "📱 Open Private Chat",
                    url=f"https://t.me/{bot_username}?start=getmovie_{movie_id}"
                )
            ]]))

    # Handle pagination
    elif data.startswith('page_'):
        parts = data.split('_')
        page = int(parts[1])
        search_query = parts[2]
        requesting_user = int(parts[3])

        if user_id != requesting_user:
            await query.answer("❌ This button is not for you!",
                               show_alert=True)
            return

        await handle_pagination(query, search_query, page, context)

    # Handle send all
    elif data.startswith('sendall_'):
        parts = data.split('_')
        page = int(parts[1])
        search_query = parts[2]
        requesting_user = int(parts[3])

        if user_id != requesting_user:
            await query.answer("❌ This button is not for you!",
                               show_alert=True)
            return

        # Check if it's in a group - if so, suggest private chat
        if query.message.chat.type in ['group', 'supergroup']:
            bot_username = context.bot.username
            await query.edit_message_text(
                f"🎬 To send all movies from page {page}, please use private chat.",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton(
                        "📱 Open Private Chat",
                        url=f"https://t.me/{bot_username}?start=sendall_{search_query}_{page}"
                    )
                ]])
            )
        else:
            await send_all_movies_page(query, search_query, page, context)


async def handle_pagination(query, search_query: str, page: int, context):
    """Handle pagination for search results"""
    movies, total_pages, total_count = movie_bot.search_movies(
        search_query, page)

    if not movies:
        await query.edit_message_text("❌ No movies found on this page.")
        return

    keyboard = []
    chat_type = query.message.chat.type

    for title, file_id, movie_id in movies:
        callback_data = f"movie_{movie_id}_{query.from_user.id}"

        # In groups, create direct URL buttons to private chat
        if chat_type in ['group', 'supergroup']:
            bot_username = context.bot.username
            keyboard.append([
                InlineKeyboardButton(
                    title, 
                    url=f"https://t.me/{bot_username}?start=getmovie_{movie_id}"
                )
            ])
        else:
            # In private chat, use callback data
            keyboard.append(
                [InlineKeyboardButton(title, callback_data=callback_data)])

    # Navigation buttons
    nav_buttons = []
    if page > 1:
        nav_buttons.append(
            InlineKeyboardButton(
                "⬅️ Previous",
                callback_data=
                f"page_{page-1}_{search_query}_{query.from_user.id}"))
    if page < total_pages:
        nav_buttons.append(
            InlineKeyboardButton(
                "Next ➡️",
                callback_data=
                f"page_{page+1}_{search_query}_{query.from_user.id}"))

    # Send all button
    if chat_type in ['group', 'supergroup']:
        # In groups, create URL button to redirect to private chat
        bot_username = context.bot.username
        nav_buttons.append(
            InlineKeyboardButton(
                "📤 Send All (This Page)",
                url=f"https://t.me/{bot_username}?start=sendall_{search_query}_{page}"
            ))
    else:
        # In private chat, use callback data
        nav_buttons.append(
            InlineKeyboardButton(
                "📤 Send All (This Page)",
                callback_data=f"sendall_{page}_{search_query}_{query.from_user.id}"
            ))

    if nav_buttons:
        keyboard.append(nav_buttons)

    reply_markup = InlineKeyboardMarkup(keyboard)
    result_text = f"🎬 Found {total_count} movies for '{search_query}'\nPage {page}/{total_pages}"

    await query.edit_message_text(result_text, reply_markup=reply_markup)


async def send_movie_file(query, movie_id: int, context):
    """Send movie file to user"""
    try:
        conn = sqlite3.connect(movie_bot.db_path)
        cursor = conn.cursor()
        cursor.execute('SELECT title, file_id FROM movies WHERE id = ?',
                       (movie_id, ))
        result = cursor.fetchone()
        conn.close()

        if not result:
            await query.answer("❌ Movie not found.", show_alert=True)
            return

        title, file_id = result

        # Show temporary status message without editing the original list
        await query.answer(f"📤 Sending: {title[:30]}...", show_alert=False)

        sent_message = await context.bot.send_document(
            chat_id=query.message.chat_id,
            document=file_id,
            caption=
            f"🎬 {title}\n\nJoin this channel : https://t.me/krushimovies\n\n⚠️ This file will be auto-deleted in {AUTO_DELETE_MINUTES} minutes."
        )

        # Schedule auto-deletion
        delete_time = time.time() + (AUTO_DELETE_MINUTES * 60)
        movie_bot.sent_files[sent_message.message_id] = {
            'chat_id': query.message.chat_id,
            'delete_time': delete_time,
            'title': title
        }

        # Schedule deletion
        asyncio.create_task(
            auto_delete_file(context.bot, sent_message.message_id,
                             query.message.chat_id, title,
                             AUTO_DELETE_MINUTES * 60))

        # Send a separate confirmation message that will auto-delete
        confirmation = await context.bot.send_message(
            chat_id=query.message.chat_id, text=f"✅ Sent: {title}")

        # Auto-delete confirmation message after 5 seconds
        asyncio.create_task(
            auto_delete_confirmation(context.bot, confirmation.message_id,
                                     query.message.chat_id, 5))

    except Exception as e:
        logger.error(f"Error sending movie: {e}")
        await query.answer("❌ Failed to send movie file.", show_alert=True)


async def send_all_movies_page(query, search_query: str, page: int, context):
    """Send all movies from current page"""
    movies, total_pages, total_count = movie_bot.search_movies(
        search_query, page)

    if not movies:
        await query.edit_message_text("❌ No movies found on this page.")
        return

    await query.edit_message_text(
        f"📤 Sending {len(movies)} movies from page {page}...")

    for title, file_id, movie_id in movies:
        try:
            sent_message = await context.bot.send_document(
                chat_id=query.message.chat_id,
                document=file_id,
                caption=
                f"🎬 {title}\n\nJoin this channel : https://t.me/krushimovies\n\n⚠️ This file will be auto-deleted in {AUTO_DELETE_MINUTES} minutes."
            )

            # Schedule auto-deletion
            delete_time = time.time() + (AUTO_DELETE_MINUTES * 60)
            movie_bot.sent_files[sent_message.message_id] = {
                'chat_id': query.message.chat_id,
                'delete_time': delete_time,
                'title': title
            }

            # Schedule deletion
            asyncio.create_task(
                auto_delete_file(context.bot, sent_message.message_id,
                                 query.message.chat_id, title,
                                 AUTO_DELETE_MINUTES * 60))

            await asyncio.sleep(0.3)  # Faster serving - reduced delay

        except Exception as e:
            logger.error(f"Error sending movie {title}: {e}")

    await query.edit_message_text(
        f"✅ Sent all {len(movies)} movies from page {page}")


async def auto_delete_file(bot: Bot, message_id: int, chat_id: int, title: str,
                           delay: int):
    """Auto delete file after specified delay"""
    await asyncio.sleep(delay)

    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
        await bot.send_message(
            chat_id=chat_id,
            text=
            f"🗑️ File deleted successfully: {title}\n\nFile was automatically removed after {AUTO_DELETE_MINUTES} minutes for privacy."
        )

        # Remove from tracking
        if message_id in movie_bot.sent_files:
            del movie_bot.sent_files[message_id]

    except Exception as e:
        logger.error(f"Error deleting message {message_id}: {e}")


async def auto_delete_confirmation(bot: Bot, message_id: int, chat_id: int,
                                   delay: int):
    """Auto delete confirmation message after specified delay"""
    await asyncio.sleep(delay)

    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except Exception as e:
        logger.error(f"Error deleting confirmation message {message_id}: {e}")


async def handle_start_parameter(update: Update,
                                 context: ContextTypes.DEFAULT_TYPE):
    """Handle start command with parameters (for redirects from groups)"""
    if context.args and context.args[0].startswith('getmovie_'):
        movie_id = int(context.args[0].split('_')[1])
        await send_movie_file_direct(update, movie_id, context)
    elif context.args and context.args[0].startswith('sendall_'):
        # Handle Send All request from group redirect
        parts = context.args[0].replace('sendall_', '').split('_')
        if len(parts) >= 2:
            search_query = parts[0]
            page = int(parts[1]) if parts[1].isdigit() else 1
            
            # Perform the search and send all movies from the page
            movies, total_pages, total_count = movie_bot.search_movies(search_query, page)
            
            if not movies:
                await update.message.reply_text(f"❌ No movies found for '{search_query}' on page {page}.")
                return
            
            await update.message.reply_text(f"📤 Sending {len(movies)} movies from page {page} of '{search_query}'...")
            
            # Send all movies from the page
            for title, file_id, movie_id in movies:
                try:
                    sent_message = await context.bot.send_document(
                        chat_id=update.effective_chat.id,
                        document=file_id,
                        caption=f"🎬 {title}\n\nJoin this channel : https://t.me/krushimovies\n\n⚠️ This file will be auto-deleted in {AUTO_DELETE_MINUTES} minutes."
                    )
                    
                    # Schedule auto-deletion
                    delete_time = time.time() + (AUTO_DELETE_MINUTES * 60)
                    movie_bot.sent_files[sent_message.message_id] = {
                        'chat_id': update.effective_chat.id,
                        'delete_time': delete_time,
                        'title': title
                    }
                    
                    # Schedule deletion
                    asyncio.create_task(
                        auto_delete_file(context.bot, sent_message.message_id,
                                        update.effective_chat.id, title,
                                        AUTO_DELETE_MINUTES * 60))
                    
                    await asyncio.sleep(0.3)  # Faster serving - reduced delay
                    
                except Exception as e:
                    logger.error(f"Error sending movie {title}: {e}")
            
            await update.message.reply_text(f"✅ Sent all {len(movies)} movies from page {page}")
    else:
        await start(update, context)


async def send_movie_file_direct(update: Update, movie_id: int, context):
    """Send movie file directly (for private chat redirects)"""
    try:
        conn = sqlite3.connect(movie_bot.db_path)
        cursor = conn.cursor()
        cursor.execute('SELECT title, file_id FROM movies WHERE id = ?',
                       (movie_id, ))
        result = cursor.fetchone()
        conn.close()

        if not result:
            await update.message.reply_text("❌ Movie not found.")
            return

        title, file_id = result

        await update.message.reply_text("📤 Sending movie file...")

        sent_message = await context.bot.send_document(
            chat_id=update.effective_chat.id,
            document=file_id,
            caption=
            f"🎬 {title}\n\nJoin this channel : https://t.me/krushimovies\n\n⚠️ This file will be auto-deleted in {AUTO_DELETE_MINUTES} minutes."
        )

        # Schedule auto-deletion
        delete_time = time.time() + (AUTO_DELETE_MINUTES * 60)
        movie_bot.sent_files[sent_message.message_id] = {
            'chat_id': update.effective_chat.id,
            'delete_time': delete_time,
            'title': title
        }

        asyncio.create_task(
            auto_delete_file(context.bot, sent_message.message_id,
                             update.effective_chat.id, title,
                             AUTO_DELETE_MINUTES * 60))

    except Exception as e:
        logger.error(f"Error sending movie directly: {e}")
        await update.message.reply_text("❌ Failed to send movie file.")


async def handle_new_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle when bot is added to a new group/channel"""
    # Check if the bot was added to the chat
    bot_user = await context.bot.get_me()
    new_members = update.message.new_chat_members
    
    if any(member.id == bot_user.id for member in new_members):
        chat = update.effective_chat
        user = update.effective_user
        
        # Add to protected groups automatically
        if chat.type in ['group', 'supergroup', 'channel']:
            success = movie_bot.add_protected_group(
                chat_id=chat.id,
                chat_title=chat.title or "Unknown",
                chat_type=chat.type,
                added_by=user.id if user else 0
            )
            
            if success:
                logger.info(f"Added protected group: {chat.title} ({chat.id})")
            
            # Send welcome message with copyright protection notice
            welcome_message = f"""
🎬 Extra Movies Bot Activated! 🛡️

✅ Copyright Protection Enabled
This {chat.type} is now protected by Extra Movies Bot!

🔍 How to use:
• Search movies by typing the name directly
• Click on movie titles to get them in private chat
• Only admins can add new movies

⚠️ Copyright Notice:
All content shared through this bot is for educational purposes only.
Users are responsible for complying with their local copyright laws.

🚀 Bot Features:
• Intelligent search with spell correction
• Auto-delete files after 25 minutes
• Private chat redirection for security
• Admin-only movie management

📱 Need help? Use /help command
            """
            
            try:
                await update.message.reply_text(welcome_message)
            except Exception as e:
                logger.error(f"Error sending welcome message: {e}")


async def handle_text_search(update: Update,
                             context: ContextTypes.DEFAULT_TYPE):
    """Handle text messages as search queries"""
    query = update.message.text.strip()

    # Ignore commands
    if query.startswith('/'):
        return

    # Check if message is "start" to show bot status
    if query.lower() == 'start':
        user_role = movie_bot.get_user_role(update.effective_user.id)

        status_text = f"""
🤖 **Extra Movies Bot is Active!** ✅

**Your Status:** {user_role}
**User ID:** `{update.effective_user.id}`

🎬 **Current Status:** Online and Ready
🔥 **Features Available:**
• Movie Search & Streaming
• Auto-delete in 25 minutes
• Smart spell correction
• Group & Private chat support

💡 **Quick Start:**
• Type any movie name to search
• Use /search <movie name>
• Forward movies to save (admins only)
• Use /stats for bot statistics (admin/owner only)

🚀 **Powered by Extra Movies - Your Bot is Running!**
        """
        await update.message.reply_text(status_text, parse_mode='Markdown')
        return

    # Perform search
    movies, total_pages, total_count = movie_bot.search_movies(query, page=1)

    if not movies:
        await update.message.reply_text(f"❌ No movies found for '{query}'")
        return

    # Create keyboard
    keyboard = []
    chat_type = update.effective_chat.type

    for title, file_id, movie_id in movies:
        callback_data = f"movie_{movie_id}_{update.effective_user.id}"

        # In groups, create direct URL buttons to private chat
        if chat_type in ['group', 'supergroup']:
            bot_username = context.bot.username
            keyboard.append([
                InlineKeyboardButton(
                    title, 
                    url=f"https://t.me/{bot_username}?start=getmovie_{movie_id}"
                )
            ])
        else:
            # In private chat, use callback data
            keyboard.append(
                [InlineKeyboardButton(title, callback_data=callback_data)])

    # Add navigation buttons
    nav_buttons = []
    if total_pages > 1:
        nav_buttons.append(
            InlineKeyboardButton(
                "Next ➡️",
                callback_data=f"page_2_{query}_{update.effective_user.id}"))

    # Add "Send All" button
    if chat_type in ['group', 'supergroup']:
        # In groups, create URL button to redirect to private chat
        bot_username = context.bot.username
        nav_buttons.append(
            InlineKeyboardButton(
                "📤 Send All (This Page)",
                url=f"https://t.me/{bot_username}?start=sendall_{query}_1"
            ))
    else:
        # In private chat, use callback data
        nav_buttons.append(
            InlineKeyboardButton(
                "📤 Send All (This Page)",
                callback_data=f"sendall_1_{query}_{update.effective_user.id}"))

    if nav_buttons:
        keyboard.append(nav_buttons)

    reply_markup = InlineKeyboardMarkup(keyboard)

    result_text = f"🎬 Found {total_count} movies for '{query}'\nPage 1/{total_pages}"
    if chat_type in ['group', 'supergroup']:
        result_text += "\n\n👆 Click on a movie to get it in private chat"

    await update.message.reply_text(result_text, reply_markup=reply_markup)


# Flask web interface for 24/7 operation
app = Flask(__name__)


@app.route('/health')
def health_check():
    """Health check endpoint for self-pinging"""
    global last_ping_time, bot_is_healthy
    last_ping_time = time.time()
    
    # Check if bot is still responding
    uptime = time.time() - start_time
    return {
        'status': 'healthy' if bot_is_healthy else 'unhealthy',
        'uptime': uptime,
        'last_ping': last_ping_time,
        'timestamp': datetime.now().isoformat()
    }

@app.route('/')
def home():
    return render_template_string('''
    <!DOCTYPE html>
    <html>
    <head>
        <title>Extra Movies Bot</title>
        <style>
            body { font-family: Arial, sans-serif; margin: 40px; background: #f5f5f5; }
            .container { max-width: 600px; margin: 0 auto; background: white; padding: 30px; border-radius: 10px; box-shadow: 0 2px 10px rgba(0,0,0,0.1); }
            h1 { color: #333; text-align: center; }
            .status { padding: 15px; margin: 20px 0; border-radius: 5px; text-align: center; }
            .online { background: #d4edda; color: #155724; border: 1px solid #c3e6cb; }
            .features { margin: 20px 0; }
            .feature { margin: 10px 0; padding: 10px; background: #f8f9fa; border-left: 4px solid #007bff; }
        </style>
    </head>
    <body>
        <div class="container">
            <h1>🎬 Extra Movies Bot</h1>
            <div class="status online">
                ✅ Bot is running and online!
            </div>

            <div class="features">
                <h3>Features:</h3>
                <div class="feature">📤 Forward movies to save them automatically</div>
                <div class="feature">🔍 Intelligent search with spell correction</div>
                <div class="feature">📱 Works in both groups and private chats</div>
                <div class="feature">⏰ Auto-delete files after 25 minutes</div>
                <div class="feature">👥 Admin system for movie management</div>
                <div class="feature">📄 Pagination support (10 movies per page)</div>
                <div class="feature">🎯 Send all movies from a page at once</div>
            </div>

            <div style="text-align: center; margin-top: 30px; color: #666;">
                <p>Bot is running 24/7 on Replit</p>
                <p>Powered by Extra Movies 🚀</p>
            </div>
        </div>
    </body>
    </html>
    ''')


def run_flask():
    """Run Flask app in a separate thread"""
    global flask_port
    import socket
    # Find an available port
    def find_free_port():
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(('', 0))
            s.listen(1)
            port = s.getsockname()[1]
        return port
    
    flask_port = find_free_port()
    logger.info(f"Starting Flask on port {flask_port}")
    app.run(host='0.0.0.0', port=flask_port, debug=False)


async def send_status_report(context):
    """Send automated status report to owner and admins"""
    try:
        if not OWNER_ID and not ADMIN_IDS:
            return
        
        # Get current stats
        conn = sqlite3.connect(movie_bot.db_path)
        cursor = conn.cursor()
        
        # Total movies
        cursor.execute('SELECT COUNT(*) FROM movies')
        total_movies = cursor.fetchone()[0]
        
        # Movies added in last 24 hours
        yesterday = datetime.now() - timedelta(days=1)
        cursor.execute(
            'SELECT COUNT(*) FROM movies WHERE added_date > ?',
            (yesterday.isoformat(),)
        )
        movies_24h = cursor.fetchone()[0]
        
        # Get recent movies
        cursor.execute(
            'SELECT title FROM movies ORDER BY id DESC LIMIT 5'
        )
        recent_movies = cursor.fetchall()
        conn.close()
        
        # Create status report
        uptime_hours = (time.time() - start_time) / 3600
        status_report = f"""
🤖 AUTOMATED BOT STATUS REPORT 📊

⏰ Report Time: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}
🕐 Bot Uptime: {uptime_hours:.1f} hours

📈 DATABASE STATISTICS:
🎬 Total Movies: {total_movies}
📊 Added Last 24h: {movies_24h}
💾 Sent Files Tracking: {len(movie_bot.sent_files)}

🎯 RECENT ACTIVITY:
        """
        
        for i, (title,) in enumerate(recent_movies, 1):
            clean_title = title.replace(' - Powered by Extra Movies', '')[:40]
            status_report += f"\n{i}. {clean_title}..."
        
        status_report += f"""

✅ STATUS: Bot is running smoothly
🔄 Next Report: In 12 hours

🚀 Extra Movies Bot - Automated Status Update
        """
        
        # Send to owner
        if OWNER_ID:
            try:
                await context.bot.send_message(
                    chat_id=OWNER_ID,
                    text=status_report
                )
                logger.info(f"Status report sent to owner {OWNER_ID}")
            except Exception as e:
                logger.error(f"Failed to send status report to owner: {e}")
        
        # Send to admins
        for admin_id in ADMIN_IDS:
            try:
                await context.bot.send_message(
                    chat_id=admin_id,
                    text=status_report
                )
                logger.info(f"Status report sent to admin {admin_id}")
            except Exception as e:
                logger.error(f"Failed to send status report to admin {admin_id}: {e}")
    
    except Exception as e:
        logger.error(f"Error in automated status reporting: {e}")


async def periodic_status_check(context):
    """Check if it's time to send status report"""
    global last_status_report
    current_time = time.time()
    
    if current_time - last_status_report >= STATUS_REPORT_INTERVAL:
        await send_status_report(context)
        last_status_report = current_time


async def self_ping_check(context):
    """Self-ping health check every 2 seconds"""
    global bot_is_healthy, last_ping_time
    
    try:
        # Update health status
        bot_is_healthy = True
        
        # Ping the Flask health endpoint if port is available
        if flask_port:
            try:
                response = requests.get(f'http://localhost:{flask_port}/health', timeout=5)
                if response.status_code == 200:
                    logger.debug("Self-ping successful")
                else:
                    logger.warning(f"Health check returned status {response.status_code}")
            except requests.exceptions.RequestException as e:
                logger.warning(f"Self-ping failed: {e}")
        
    except Exception as e:
        logger.error(f"Error in self-ping check: {e}")
        bot_is_healthy = False


def restart_bot():
    """Restart the bot process"""
    logger.critical("🚨 BOT CRASH DETECTED - INITIATING AUTO-RESTART 🚨")
    
    try:
        # Send emergency notification if possible
        if OWNER_ID:
            try:
                emergency_bot = Bot(token=BOT_TOKEN)
                asyncio.run(emergency_bot.send_message(
                    chat_id=OWNER_ID,
                    text="🚨 EMERGENCY: Bot crashed and is auto-restarting! 🚨"
                ))
            except:
                pass
        
        logger.info("Restarting bot process...")
        os.execv(sys.executable, ['python'] + sys.argv)
        
    except Exception as e:
        logger.critical(f"Failed to restart bot: {e}")
        sys.exit(1)


def monitor_bot_health():
    """Monitor bot health in a separate thread"""
    global bot_is_healthy, last_ping_time
    
    while True:
        try:
            current_time = time.time()
            
            # Check if bot has been unresponsive for too long
            if current_time - last_ping_time > PING_INTERVAL * 5:  # 10 seconds grace period
                logger.error("Bot appears to be unresponsive - triggering restart")
                restart_bot()
            
            # Check if health status is bad
            if not bot_is_healthy:
                logger.error("Bot health status is unhealthy - triggering restart")
                restart_bot()
            
            time.sleep(PING_INTERVAL)
            
        except Exception as e:
            logger.error(f"Error in health monitoring: {e}")
            time.sleep(PING_INTERVAL)


async def update_ping_time(context):
    """Update ping time to show bot is alive"""
    global last_ping_time, bot_is_healthy
    last_ping_time = time.time()
    bot_is_healthy = True


def main():
    """Main function to run the bot"""
    global start_time, last_ping_time
    start_time = time.time()
    last_ping_time = start_time
    
    # Start Flask app in background
    flask_thread = threading.Thread(target=run_flask, daemon=True)
    flask_thread.start()
    
    # Start health monitoring in background
    health_thread = threading.Thread(target=monitor_bot_health, daemon=True)
    health_thread.start()

    # Create bot application
    application = Application.builder().token(BOT_TOKEN).build()
    
    # Add error handler for conflicts
    async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Log errors caused by Updates."""
        if "Conflict" in str(context.error):
            logger.warning("Bot conflict detected - another instance may be running")
            return
        logger.error(f"Exception while handling an update: {context.error}")
    
    application.add_error_handler(error_handler)

    # Add handlers
    application.add_handler(CommandHandler("start", handle_start_parameter))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("search", search_movies))
    application.add_handler(CommandHandler("makeadmin", make_admin))
    application.add_handler(CommandHandler("stats", stats))
    application.add_handler(CommandHandler("owner", owner_commands))
    
    # Handle new chat members (when bot is added to groups)
    application.add_handler(MessageHandler(filters.StatusUpdate.NEW_CHAT_MEMBERS, handle_new_chat_member))

    # Handle forwarded messages (all media types)
    application.add_handler(
        MessageHandler(
            filters.VIDEO | filters.Document.ALL | filters.AUDIO
            | filters.ANIMATION, handle_forwarded_message))

    # Handle text messages as search queries
    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_search))

    # Handle button callbacks
    application.add_handler(CallbackQueryHandler(button_callback))
    
    # Add periodic status reporting and health monitoring
    try:
        job_queue = application.job_queue
        if job_queue:
            # Status reporting every hour
            job_queue.run_repeating(periodic_status_check, interval=3600, first=3600)
            logger.info("Automated status reporting enabled - reports every 12 hours")
            
            # Self-ping health check every 2 seconds
            job_queue.run_repeating(self_ping_check, interval=PING_INTERVAL, first=1)
            logger.info(f"Self-ping health monitoring enabled - checking every {PING_INTERVAL} seconds")
            
            # Update ping time every second to show bot is alive
            job_queue.run_repeating(update_ping_time, interval=1, first=1)
            logger.info("Health status updates enabled")
            
        else:
            logger.warning("Job queue not available - monitoring features disabled")
    except Exception as e:
        logger.error(f"Failed to set up automated monitoring: {e}")

    # Start the bot
    logger.info("Starting Extra Movies Bot...")
    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == '__main__':
    main()
