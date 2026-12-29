# Azzurro Hotels Ops Agent

Event-driven Python agent for the Azzurro Hotels API ([https://ai-interview.azzurrohotels.com/api/hotel/v1](https://ai-interview.azzurrohotels.com/api/hotel/v1)).

## What It Does
- Polls /events with deduplication and reconciles state against /rooms and /bookings without clobbering active stays.
- Assigns and re-evaluates rooms using tier ranks, floor rules, and constraint extraction across bookings and guest messages.
- Dispatches cleaners and repairs with 409 and cleaner_inside handling, replies to messages with escalations, and evacuates rooms during notices.

## Setup
1. Install dependencies: pip install requests
2. Set your key: $env:HOTEL_API_KEY="your_api_key_here"
3. Run: python hotel_bot.py
