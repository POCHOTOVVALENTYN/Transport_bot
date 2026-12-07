from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from typing import Any, Literal, Optional

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from telegram import InlineKeyboardMarkup, InputMediaPhoto, Message
from telegram.constants import ParseMode
from telegram.error import BadRequest

from database.db import AsyncSessionLocal, TelegramMediaCache
from utils.logger import logger

SendMode = Literal["photo", "document"]

_HASH_CHUNK_SIZE = 65536

# Легковагові модульні кеші (< кілька КБ RAM):
# _memory_cache: (bot_id, cache_key) -> (file_sha256, file_id)
_memory_cache: dict[tuple[int, str], tuple[str, str]] = {}
# _file_hash_cache: str(path) -> (mtime_ns, size, sha256)
_file_hash_cache: dict[str, tuple[int, int, str]] = {}
# _upload_locks: (bot_id, cache_key) -> asyncio.Lock
_upload_locks: dict[tuple[int, str], asyncio.Lock] = {}


def clear_runtime_media_cache() -> None:
    """Очищує in-memory кеші та локи (використовується в тестах або при ручному скиданні)."""
    _memory_cache.clear()
    _file_hash_cache.clear()
    _upload_locks.clear()


def _resolve_bot_id(bot: Any) -> int:
    """Безпечно визначає числовий ID поточного бота для ізоляції кешу Prod/Dev."""
    raw_id = getattr(bot, "id", None)
    if isinstance(raw_id, int) and raw_id > 0:
        return raw_id

    token = getattr(bot, "token", "") or ""
    if ":" in token:
        prefix = token.split(":", 1)[0]
        if prefix.isdigit():
            return int(prefix)
    return 0


def compute_file_sha256(file_path: Path) -> str:
    """
    Обчислює SHA-256 хеш локального файлу потоково (чанками по 64 КБ).
    Кешує результат за (mtime_ns, size), щоб уникати зайвого читання диска.
    """
    resolved_path = Path(file_path)
    if not resolved_path.is_file():
        raise FileNotFoundError(f"Media file not found: {resolved_path}")

    stat = resolved_path.stat()
    cache_id = str(resolved_path)
    cached_entry = _file_hash_cache.get(cache_id)
    if cached_entry and cached_entry[0] == stat.st_mtime_ns and cached_entry[1] == stat.st_size:
        return cached_entry[2]

    hasher = hashlib.sha256()
    with open(resolved_path, "rb") as file_obj:
        while chunk := file_obj.read(_HASH_CHUNK_SIZE):
            hasher.update(chunk)

    digest = hasher.hexdigest()
    _file_hash_cache[cache_id] = (stat.st_mtime_ns, stat.st_size, digest)
    return digest


async def get_cached_file_id(
    bot_id: int,
    cache_key: str,
    current_sha256: str,
    session_factory: Any = None,
) -> Optional[str]:
    """Повертає актуальний Telegram file_id з RAM-кешу або SQLite, якщо SHA-256 збігається."""
    mem_key = (bot_id, cache_key)
    mem_entry = _memory_cache.get(mem_key)
    if mem_entry is not None:
        saved_sha, saved_file_id = mem_entry
        if saved_sha == current_sha256:
            return saved_file_id

    factory = session_factory or AsyncSessionLocal
    try:
        async with factory() as session:
            result = await session.execute(
                select(TelegramMediaCache).where(
                    TelegramMediaCache.bot_id == bot_id,
                    TelegramMediaCache.cache_key == cache_key,
                )
            )
            row = result.scalar_one_or_none()
            if row and row.file_sha256 == current_sha256 and row.file_id:
                _memory_cache[mem_key] = (row.file_sha256, row.file_id)
                return row.file_id
    except Exception as err:
        logger.warning(f"⚠️ Media cache DB read failed for {cache_key}: {err}")

    return None


async def save_cached_file_id(
    bot_id: int,
    cache_key: str,
    file_sha256: str,
    file_id: str,
    send_mode: SendMode,
    session_factory: Any = None,
) -> None:
    """Зберігає (або оновлює) Telegram file_id у SQLite та RAM-кеші."""
    if not file_id:
        return

    _memory_cache[(bot_id, cache_key)] = (file_sha256, file_id)
    factory = session_factory or AsyncSessionLocal

    try:
        async with factory() as session:
            result = await session.execute(
                select(TelegramMediaCache).where(
                    TelegramMediaCache.bot_id == bot_id,
                    TelegramMediaCache.cache_key == cache_key,
                )
            )
            existing = result.scalar_one_or_none()
            if existing:
                existing.file_sha256 = file_sha256
                existing.file_id = file_id
                existing.send_mode = send_mode
            else:
                session.add(
                    TelegramMediaCache(
                        bot_id=bot_id,
                        cache_key=cache_key,
                        file_sha256=file_sha256,
                        file_id=file_id,
                        send_mode=send_mode,
                    )
                )
            await session.commit()
    except IntegrityError:
        async with factory() as session:
            result = await session.execute(
                select(TelegramMediaCache).where(
                    TelegramMediaCache.bot_id == bot_id,
                    TelegramMediaCache.cache_key == cache_key,
                )
            )
            existing = result.scalar_one_or_none()
            if existing:
                existing.file_sha256 = file_sha256
                existing.file_id = file_id
                existing.send_mode = send_mode
                await session.commit()
    except Exception as err:
        logger.warning(f"⚠️ Media cache DB write failed for {cache_key}: {err}")


async def invalidate_cached_file_id(
    bot_id: int,
    cache_key: str,
    session_factory: Any = None,
) -> None:
    """Видаляє застарілий або невалідний file_id із RAM-кешу та SQLite."""
    _memory_cache.pop((bot_id, cache_key), None)
    factory = session_factory or AsyncSessionLocal
    try:
        async with factory() as session:
            await session.execute(
                delete(TelegramMediaCache).where(
                    TelegramMediaCache.bot_id == bot_id,
                    TelegramMediaCache.cache_key == cache_key,
                )
            )
            await session.commit()
    except Exception as err:
        logger.warning(f"⚠️ Media cache DB invalidate failed for {cache_key}: {err}")


def _extract_file_id(sent_message: Message, send_mode: SendMode) -> Optional[str]:
    """Витягує Telegram file_id з об'єкта надісланого повідомлення."""
    if send_mode == "photo":
        photos = getattr(sent_message, "photo", None)
        if photos:
            return photos[-1].file_id
        return None

    document = getattr(sent_message, "document", None)
    if document:
        return document.file_id
    return None


async def _dispatch_cached_send(
    bot: Any,
    chat_id: int,
    send_mode: SendMode,
    file_id: str,
    caption: str,
    reply_markup: Optional[InlineKeyboardMarkup],
    parse_mode: Optional[str],
) -> Message:
    """Надсилає медіа за вже кешованим file_id (0 байт вихідного файлового трафіку)."""
    if send_mode == "photo":
        return await bot.send_photo(
            chat_id=chat_id,
            photo=file_id,
            caption=caption,
            reply_markup=reply_markup,
            parse_mode=parse_mode,
        )

    return await bot.send_document(
        chat_id=chat_id,
        document=file_id,
        caption=caption,
        reply_markup=reply_markup,
        parse_mode=parse_mode,
    )


async def _dispatch_disk_upload(
    bot: Any,
    chat_id: int,
    send_mode: SendMode,
    file_path: Path,
    caption: str,
    reply_markup: Optional[InlineKeyboardMarkup],
    parse_mode: Optional[str],
    filename: Optional[str] = None,
    thumbnail_path: Optional[Path] = None,
) -> Message:
    """Одноразово завантажує локальний файл на сервери Telegram."""
    with open(file_path, "rb") as media_file:
        if send_mode == "photo":
            return await bot.send_photo(
                chat_id=chat_id,
                photo=media_file,
                caption=caption,
                reply_markup=reply_markup,
                parse_mode=parse_mode,
            )

        doc_kwargs: dict[str, Any] = {
            "chat_id": chat_id,
            "document": media_file,
            "caption": caption,
            "reply_markup": reply_markup,
            "parse_mode": parse_mode,
        }
        if filename:
            doc_kwargs["filename"] = filename

        if thumbnail_path and Path(thumbnail_path).is_file():
            with open(thumbnail_path, "rb") as thumb_file:
                doc_kwargs["thumbnail"] = thumb_file
                return await bot.send_document(**doc_kwargs)

        return await bot.send_document(**doc_kwargs)


async def send_cached_media(
    bot: Any,
    chat_id: int,
    cache_key: str,
    file_path: Path,
    send_mode: SendMode,
    caption: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
    filename: Optional[str] = None,
    thumbnail_path: Optional[Path] = None,
    parse_mode: Optional[str] = ParseMode.HTML,
    session_factory: Any = None,
) -> Message:
    """
    Надсилає фото або документ із прозорим кешуванням Telegram file_id:
    1. Якщо є валідний кеш (SHA-256 збігається) — миттєво шле за file_id.
    2. Якщо file_id протух (BadRequest) — автоматично скидає кеш і перезавантажує файл.
    3. Якщо кешу немає — завантажує файл 1 раз під asyncio.Lock і кешує file_id у SQLite + RAM.
    """
    resolved_path = Path(file_path)
    current_sha256 = compute_file_sha256(resolved_path)
    bot_id = _resolve_bot_id(bot)

    cached_file_id = await get_cached_file_id(
        bot_id=bot_id,
        cache_key=cache_key,
        current_sha256=current_sha256,
        session_factory=session_factory,
    )
    if cached_file_id:
        try:
            sent_msg = await _dispatch_cached_send(
                bot=bot,
                chat_id=chat_id,
                send_mode=send_mode,
                file_id=cached_file_id,
                caption=caption,
                reply_markup=reply_markup,
                parse_mode=parse_mode,
            )
            logger.info(f"⚡ Media cache HIT: key={cache_key}, mode={send_mode}")
            return sent_msg
        except BadRequest as err:
            logger.warning(f"⚠️ Cached file_id rejected by Telegram for {cache_key}: {err}. Re-uploading.")
            await invalidate_cached_file_id(bot_id=bot_id, cache_key=cache_key, session_factory=session_factory)

    lock = _upload_locks.setdefault((bot_id, cache_key), asyncio.Lock())
    async with lock:
        # Double-checked locking: інша корутина вже могла завантажити цей самий файл
        cached_file_id = await get_cached_file_id(
            bot_id=bot_id,
            cache_key=cache_key,
            current_sha256=current_sha256,
            session_factory=session_factory,
        )
        if cached_file_id:
            try:
                sent_msg = await _dispatch_cached_send(
                    bot=bot,
                    chat_id=chat_id,
                    send_mode=send_mode,
                    file_id=cached_file_id,
                    caption=caption,
                    reply_markup=reply_markup,
                    parse_mode=parse_mode,
                )
                logger.info(f"⚡ Media cache HIT (after lock): key={cache_key}, mode={send_mode}")
                return sent_msg
            except BadRequest as err:
                logger.warning(f"⚠️ Cached file_id rejected after lock for {cache_key}: {err}")
                await invalidate_cached_file_id(bot_id=bot_id, cache_key=cache_key, session_factory=session_factory)

        logger.info(f"⬆️ Media cache MISS: uploading {resolved_path.name} (key={cache_key}, mode={send_mode})")
        sent_msg = await _dispatch_disk_upload(
            bot=bot,
            chat_id=chat_id,
            send_mode=send_mode,
            file_path=resolved_path,
            caption=caption,
            reply_markup=reply_markup,
            parse_mode=parse_mode,
            filename=filename,
            thumbnail_path=thumbnail_path,
        )
        new_file_id = _extract_file_id(sent_msg, send_mode)
        if new_file_id:
            await save_cached_file_id(
                bot_id=bot_id,
                cache_key=cache_key,
                file_sha256=current_sha256,
                file_id=new_file_id,
                send_mode=send_mode,
                session_factory=session_factory,
            )
            logger.info(f"💾 Media cache SAVED: key={cache_key}, sha256={current_sha256[:12]}")
        return sent_msg


async def try_edit_cached_photo(
    query: Any,
    bot: Any,
    cache_key: str,
    file_path: Path,
    caption: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
    parse_mode: Optional[str] = ParseMode.HTML,
    session_factory: Any = None,
) -> bool:
    """
    Намагається безшовно оновити поточне фото-повідомлення через edit_message_media,
    якщо для нового зображення вже є валідний кешований file_id.
    Повертає True при успішному редагуванні або False, якщо потрібен звичайний send_cached_media.
    """
    message = getattr(query, "message", None)
    if not message or not getattr(message, "photo", None):
        return False

    resolved_path = Path(file_path)
    current_sha256 = compute_file_sha256(resolved_path)
    bot_id = _resolve_bot_id(bot)
    cached_file_id = await get_cached_file_id(
        bot_id=bot_id,
        cache_key=cache_key,
        current_sha256=current_sha256,
        session_factory=session_factory,
    )
    if not cached_file_id:
        return False

    try:
        await query.edit_message_media(
            media=InputMediaPhoto(
                media=cached_file_id,
                caption=caption,
                parse_mode=parse_mode,
            ),
            reply_markup=reply_markup,
        )
        logger.info(f"⚡ Media cache HIT (edit_message_media): key={cache_key}")
        return True
    except BadRequest as err:
        err_text = str(err).lower()
        if "message is not modified" in err_text:
            return True
        if "file_id" in err_text or "wrong file identifier" in err_text:
            await invalidate_cached_file_id(bot_id=bot_id, cache_key=cache_key, session_factory=session_factory)
        logger.warning(f"⚠️ edit_message_media fallback for {cache_key}: {err}")
        return False
    except Exception as err:
        logger.warning(f"⚠️ edit_message_media unexpected fallback for {cache_key}: {err}")
        return False
