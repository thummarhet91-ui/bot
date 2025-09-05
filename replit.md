# Movie Telegram Bot

## Overview

This is a Telegram bot application designed for managing and distributing movie files. The bot allows users to search for movies, browse through a paginated interface, and receive movie files directly through Telegram. It includes admin functionality for managing the movie database and features like auto-deletion of sent files for privacy and storage management.

## User Preferences

Preferred communication style: Simple, everyday language.

## System Architecture

### Core Application Structure
- **Main Application**: Single-file Python application (`main.py`) containing all bot logic
- **Database Layer**: SQLite database for local data persistence
- **Bot Framework**: python-telegram-bot library for Telegram API integration
- **Web Interface**: Flask-based monitoring dashboard (embedded in main application)

### Data Architecture
- **SQLite Database**: Local file-based storage (`movies.db`)
  - Movies table storing title, file_id, file_name, and metadata
  - Simple relational structure optimized for search and retrieval
- **In-Memory Tracking**: Dictionary-based tracking of sent files for auto-deletion feature

### Bot Architecture
- **Command Handlers**: Separate handlers for different bot commands and interactions
- **Message Processing**: Text search functionality with fuzzy matching capabilities
- **Pagination System**: Inline keyboard-based navigation for large result sets
- **Auto-Deletion**: Time-based file cleanup system (25-minute default)

### Authentication & Authorization
- **Admin System**: Environment variable-based admin user configuration
- **Owner Privileges**: Special owner role with elevated permissions
- **Role-Based Access**: Different command access levels based on user roles

### Search & Matching
- **Fuzzy Search**: textdistance library for approximate string matching
- **Multi-Field Search**: Searches across movie titles and file names
- **Result Pagination**: Chunked results with navigation controls

## External Dependencies

### Required Python Packages
- **python-telegram-bot**: Primary Telegram Bot API wrapper
- **Flask**: Web framework for monitoring dashboard
- **textdistance**: Fuzzy string matching for search functionality
- **sqlite3**: Built-in SQLite database interface
- **asyncio**: Asynchronous programming support

### External Services
- **Telegram Bot API**: Core messaging and file distribution platform
- **SQLite**: Local database engine (no external database service required)

### Environment Configuration
- **BOT_TOKEN**: Telegram bot authentication token
- **ADMIN_IDS**: Comma-separated list of admin user IDs
- **OWNER_ID**: Primary owner user ID for elevated permissions

### System Requirements
- Python 3.7+ runtime environment
- File system access for SQLite database storage
- Network connectivity for Telegram API communication