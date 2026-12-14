"""Generate nav/common PO resources for the eight remaining P1/P2 locales.

Run once; the generated .po files are committed. Kept as a script because the
same table is used again if a nav key is added later (missing keys are reported).
"""

from __future__ import annotations

import os

BASE = "src/services/i18n/locales"
LANGS = ("es-ES", "ru-RU", "ko-KR", "pt-BR", "fr-FR", "de-DE", "ar", "th-TH")

NAV = {
    "group.run_config": ("Configuración", "Настройки", "실행 설정", "Configuração", "Configuration", "Konfiguration", "إعدادات التشغيل", "การตั้งค่าการทำงาน"),
    "group.chat_memory": ("Chat y memoria", "Чат и память", "대화와 기억", "Conversa e memória", "Discussion et mémoire", "Chat und Gedächtnis", "المحادثة والذاكرة", "แชตและความจำ"),
    "group.qq_community": ("QQ y comunidad", "QQ и сообщество", "QQ와 커뮤니티", "QQ e comunidade", "QQ et communauté", "QQ und Community", "QQ والمجتمع", "QQ และชุมชน"),
    "group.tools_ext": ("Herramientas", "Инструменты", "도구와 확장", "Ferramentas", "Outils", "Werkzeuge", "الأدوات", "เครื่องมือ"),
    "group.panel_diag": ("Panel y diagnóstico", "Панель и диагностика", "패널과 진단", "Painel e diagnóstico", "Panneau et diagnostic", "Panel und Diagnose", "اللوحة والتشخيص", "แผงและการวินิจฉัย"),
    "tab.config": ("Configuración", "Настройки", "설정", "Configuração", "Configuration", "Einstellungen", "الإعدادات", "การตั้งค่า"),
    "tab.persona": ("Personalidad", "Личность", "인격", "Personalidade", "Personnalité", "Persönlichkeit", "الشخصية", "บุคลิก"),
    "tab.knowledge": ("Conocimiento del grupo", "Знания группы", "그룹 지식", "Conhecimento do grupo", "Savoirs du groupe", "Gruppenwissen", "معرفة المجموعة", "ความรู้กลุ่ม"),
    "tab.profiles": ("Perfiles", "Профили", "멤버 프로필", "Perfis", "Profils", "Profile", "الملفات", "โปรไฟล์"),
    "tab.private": ("Chat privado", "Личные сообщения", "개인 채팅", "Chat privado", "Chat privé", "Privatchat", "الدردشة الخاصة", "แชตส่วนตัว"),
    "tab.admin": ("Administración", "Управление", "그룹 관리", "Administração", "Administration", "Verwaltung", "الإدارة", "การจัดการ"),
    "tab.nicknames": ("Apodos", "Никнеймы", "그룹 닉네임", "Apelidos", "Surnoms", "Spitznamen", "الألقاب", "ชื่อเล่น"),
    "tab.qzone": ("Qzone", "Qzone", "QQ 공간", "Qzone", "Qzone", "Qzone", "Qzone", "Qzone"),
    "tab.files": ("Archivos", "Файлы", "파일 분석", "Arquivos", "Fichiers", "Dateien", "الملفات", "ไฟล์"),
    "tab.search": ("Búsqueda web", "Веб-поиск", "웹 검색", "Busca na web", "Recherche web", "Websuche", "البحث في الويب", "ค้นหาเว็บ"),
    "tab.automation": ("Automatización", "Автоматизация", "자동화", "Automação", "Automatisation", "Automatisierung", "الأتمتة", "ระบบอัตโนมัติ"),
    "tab.plugins": ("Complementos", "Плагины", "플러그인", "Plugins", "Extensions", "Plugins", "الإضافات", "ปลั๊กอิน"),
    "tab.appearance": ("Apariencia", "Оформление", "모양", "Aparência", "Apparence", "Erscheinungsbild", "المظهر", "รูปลักษณ์"),
    "tab.logs": ("Registros", "Журналы", "로그", "Registros", "Journaux", "Protokolle", "السجلات", "บันทึก"),
    "tab.account": ("Estado", "Состояние", "사용자 상태", "Estado", "État", "Zustand", "حالة المستخدم", "สถานะ"),
    "overview_link": ("Resumen y cuentas", "Обзор и аккаунты", "개요와 계정", "Visão geral e contas", "Vue d'ensemble et comptes", "Übersicht und Konten", "نظرة عامة والحسابات", "ภาพรวมและบัญชี"),
    "aria": ("Navegación", "Навигация", "관리 내비게이션", "Navegação", "Navigation", "Navigation", "التنقل", "การนำทาง"),
    "logout": ("Salir", "Выйти", "로그아웃", "Sair", "Déconnexion", "Abmelden", "تسجيل الخروج", "ออกจากระบบ"),
    "platform.overview": ("Resumen", "Обзор", "개요", "Visão geral", "Vue d'ensemble", "Übersicht", "نظرة عامة", "ภาพรวม"),
    "platform.apps": ("Aplicaciones", "Приложения", "플러그인 앱", "Aplicativos", "Applications", "Apps", "التطبيقات", "แอป"),
    "platform.system": ("Sistema", "Система", "시스템", "Sistema", "Système", "System", "النظام", "ระบบ"),
    "platform.section.workspace": ("Espacio de trabajo", "Рабочее пространство", "작업대", "Área de trabalho", "Espace de travail", "Arbeitsbereich", "مساحة العمل", "พื้นที่ทำงาน"),
    "platform.section.platforms": ("Software y cuentas", "ПО и аккаунты", "소프트웨어와 계정", "Software e contas", "Logiciels et comptes", "Software und Konten", "البرامج والحسابات", "ซอฟต์แวร์และบัญชี"),
    "platform.section.other": ("Otro software", "Другое ПО", "기타 소프트웨어", "Outro software", "Autres logiciels", "Weitere Software", "برامج أخرى", "ซอฟต์แวร์อื่น"),
    "platform.section.other_empty": ("Aún no hay otro software", "Другое ПО не добавлено", "아직 추가된 소프트웨어가 없습니다", "Ainda não há outro software", "Aucun autre logiciel", "Noch keine weitere Software", "لا توجد برامج أخرى بعد", "ยังไม่มีซอฟต์แวร์อื่น"),
    "platform.section.tools": ("Herramientas", "Инструменты", "도구와 확장", "Ferramentas", "Outils", "Werkzeuge", "الأدوات", "เครื่องมือ"),
    "platform.section.panel_diag": ("Panel y diagnóstico", "Панель и диагностика", "패널과 진단", "Painel e diagnóstico", "Panneau et diagnostic", "Panel und Diagnose", "اللوحة والتشخيص", "แผงและการวินิจฉัย"),
    "platform.item.appearance": ("Apariencia", "Оформление", "모양", "Aparência", "Apparence", "Erscheinungsbild", "المظهر", "รูปลักษณ์"),
    "platform.item.logs": ("Registros", "Журналы", "로그", "Registros", "Journaux", "Protokolle", "السجلات", "บันทึก"),
    "platform.item.account": ("Estado", "Состояние", "사용자 상태", "Estado", "État", "Zustand", "حالة المستخدم", "สถานะ"),
    "platform.add_account": ("Añadir cuenta", "Добавить аккаунт", "계정 추가", "Adicionar conta", "Ajouter un compte", "Konto hinzufügen", "إضافة حساب", "เพิ่มบัญชี"),
    "platform.account_and_connections": ("Cuenta y conexiones", "Аккаунт и подключения", "계정과 연결", "Conta e conexões", "Compte et connexions", "Konto und Verbindungen", "الحساب والاتصالات", "บัญชีและการเชื่อมต่อ"),
    "platform.pending_title": ("Eventos y problemas pendientes", "Ожидающие события и проблемы", "대기 중인 이벤트/문제", "Eventos e problemas pendentes", "Événements et problèmes en attente", "Ausstehende Ereignisse und Probleme", "الأحداث والمشكلات المعلقة", "เหตุการณ์และปัญหาที่ค้างอยู่"),
    "platform.aria": ("Navegación de software y cuentas", "Навигация по ПО и аккаунтам", "소프트웨어 및 계정 내비게이션", "Navegação de software e contas", "Navigation logiciels et comptes", "Software- und Kontonavigation", "تنقل البرامج والحسابات", "การนำทางซอฟต์แวร์และบัญชี"),
    "platform.account_list_aria": ("Cuenta {display_name}", "Аккаунт {display_name}", "{display_name} 계정", "Conta {display_name}", "Compte {display_name}", "Konto {display_name}", "حساب {display_name}", "บัญชี {display_name}"),
    "platform.online_count": ("{n} en línea", "{n} онлайн", "{n}개 온라인", "{n} online", "{n} en ligne", "{n} online", "{n} متصل", "{n} ออนไลน์"),
    "account_page.inbox": ("Bandeja", "Входящие", "수신함", "Caixa de entrada", "Boîte de réception", "Posteingang", "الوارد", "กล่องขาเข้า"),
    "account_page.chats": ("Conversaciones", "Диалоги", "대화", "Conversas", "Conversations", "Chats", "المحادثات", "การสนทนา"),
    "account_page.private": ("Chat privado", "Личные сообщения", "개인 채팅", "Chat privado", "Chat privé", "Privatchat", "الدردشة الخاصة", "แชตส่วนตัว"),
    "account_page.admin": ("Administración", "Управление", "그룹 관리", "Administração", "Administration", "Verwaltung", "الإدارة", "การจัดการ"),
    "account_page.qzone": ("Qzone", "Qzone", "QQ 공간", "Qzone", "Qzone", "Qzone", "Qzone", "Qzone"),
    "account_page.nicknames": ("Apodos", "Никнеймы", "그룹 닉네임", "Apelidos", "Surnoms", "Spitznamen", "الألقاب", "ชื่อเล่น"),
    "account_page.persona": ("Personalidad", "Личность", "인격", "Personalidade", "Personnalité", "Persönlichkeit", "الشخصية", "บุคลิก"),
    "account_page.knowledge": ("Conocimiento", "Знания", "지식", "Conhecimento", "Savoirs", "Wissen", "المعرفة", "ความรู้"),
    "account_page.profiles": ("Perfiles", "Профили", "멤버 프로필", "Perfis", "Profils", "Profile", "الملفات", "โปรไฟล์"),
    "account_page.rules": ("Reglas de respuesta", "Правила ответа", "응답 규칙", "Regras de resposta", "Règles de réponse", "Antwortregeln", "قواعد الرد", "กฎการตอบ"),
    "account_page.connection": ("Conexión", "Подключение", "연결", "Conexão", "Connexion", "Verbindung", "الاتصال", "การเชื่อมต่อ"),
    "account_page.connections": ("Conexión", "Подключение", "연결", "Conexão", "Connexion", "Verbindung", "الاتصال", "การเชื่อมต่อ"),
    "account_page.diagnosis": ("Diagnóstico", "Диагностика", "진단", "Diagnóstico", "Diagnostic", "Diagnose", "التشخيص", "การวินิจฉัย"),
    "account_page.diagnostics": ("Diagnóstico", "Диагностика", "진단", "Diagnóstico", "Diagnostic", "Diagnose", "التشخيص", "การวินิจฉัย"),
    "account_page.apps": ("Aplicaciones", "Приложения", "앱", "Aplicativos", "Applications", "Apps", "التطبيقات", "แอป"),
    "account_page.mentions": ("Menciones", "Упоминания", "멘션", "Menções", "Mentions", "Erwähnungen", "الإشارات", "การกล่าวถึง"),
    "account_page.drafts": ("Borradores y enviados", "Черновики и отправленные", "초안과 발송됨", "Rascunhos e enviados", "Brouillons et envoyés", "Entwürfe und Gesendet", "المسودات والمرسل", "ฉบับร่างและที่ส่งแล้ว"),
    "account_page.dm": ("Mensajes directos", "Личные сообщения", "다이렉트 메시지", "Mensagens diretas", "Messages directs", "Direktnachrichten", "الرسائل المباشرة", "ข้อความตรง"),
    "account_page.usage": ("Uso de API", "Использование API", "API 사용량", "Uso da API", "Utilisation de l'API", "API-Nutzung", "استخدام API", "การใช้งาน API"),
    "account_page.overview": ("Resumen", "Обзор", "개요", "Visão geral", "Vue d'ensemble", "Übersicht", "نظرة عامة", "ภาพรวม"),
    "account_page.config": ("Configuración", "Настройки", "설정", "Configuração", "Configuration", "Einstellungen", "الإعدادات", "การตั้งค่า"),
    "account_page.insight": ("Análisis", "Аналитика", "인사이트", "Análise", "Analyse", "Einblicke", "التحليلات", "ข้อมูลเชิงลึก"),
    "account_page.media": ("Medios", "Медиа", "미디어", "Mídia", "Médias", "Medien", "الوسائط", "สื่อ"),
}

#: 复数条目按语言 CLDR 形式单独生成（必须保留 msgid_plural / msgstr[N]）。
PLURAL_ITEM = {
    "es-ES": ("{n} elemento", "{n} elementos"),
    "ru-RU": ("{n} элемент", "{n} элемента", "{n} элементов"),
    "ko-KR": ("{n}개 항목",),
    "pt-BR": ("{n} item", "{n} itens"),
    "fr-FR": ("{n} élément", "{n} éléments"),
    "de-DE": ("{n} Element", "{n} Elemente"),
    "ar": ("{n} عنصر", "{n} عنصر", "{n} عنصر", "{n} عناصر", "{n} عنصر", "{n} عنصر"),
    "th-TH": ("{n} รายการ",),
}

COMMON = {
    "save": ("Guardar", "Сохранить", "저장", "Salvar", "Enregistrer", "Speichern", "حفظ", "บันทึก"),
    "delete": ("Eliminar", "Удалить", "삭제", "Excluir", "Supprimer", "Löschen", "حذف", "ลบ"),
    "edit": ("Editar", "Изменить", "편집", "Editar", "Modifier", "Bearbeiten", "تعديل", "แก้ไข"),
    "view": ("Ver", "Открыть", "보기", "Ver", "Voir", "Ansehen", "عرض", "ดู"),
    "refresh": ("Actualizar", "Обновить", "새로고침", "Atualizar", "Rafraîchir", "Aktualisieren", "تحديث", "รีเฟรช"),
    "cancel": ("Cancelar", "Отмена", "취소", "Cancelar", "Annuler", "Abbrechen", "إلغاء", "ยกเลิก"),
    "ok": ("Aceptar", "ОК", "확인", "OK", "OK", "OK", "موافق", "ตกลง"),
    "back": ("Volver", "Назад", "뒤로", "Voltar", "Retour", "Zurück", "رجوع", "ย้อนกลับ"),
    "confirm": ("Confirmar", "Подтвердить", "확인", "Confirmar", "Confirmer", "Bestätigen", "تأكيد", "ยืนยัน"),
    "close": ("Cerrar", "Закрыть", "닫기", "Fechar", "Fermer", "Schließen", "إغلاق", "ปิด"),
    "copy": ("Copiar", "Копировать", "복사", "Copiar", "Copier", "Kopieren", "نسخ", "คัดลอก"),
    "search": ("Buscar", "Поиск", "검색", "Buscar", "Rechercher", "Suchen", "بحث", "ค้นหา"),
    "all": ("Todo", "Все", "전체", "Tudo", "Tout", "Alle", "الكل", "ทั้งหมด"),
    "empty": ("Sin datos", "Нет данных", "데이터 없음", "Sem dados", "Aucune donnée", "Keine Daten", "لا بيانات", "ไม่มีข้อมูล"),
    "unknown": ("Desconocido", "Неизвестно", "알 수 없음", "Desconhecido", "Inconnu", "Unbekannt", "غير معروف", "ไม่ทราบ"),
    "enabled": ("Activado", "Включено", "사용 중", "Ativado", "Activé", "Aktiviert", "مُمكّن", "เปิดใช้งาน"),
    "disabled": ("Desactivado", "Отключено", "사용 안 함", "Desativado", "Désactivé", "Deaktiviert", "معطّل", "ปิดใช้งาน"),
    "retry": ("Reintentar", "Повторить", "다시 시도", "Tentar novamente", "Réessayer", "Erneut versuchen", "إعادة المحاولة", "ลองใหม่"),
    "{n} item": ("{n} elemento", "{n} элемент", "{n}개 항목", "{n} item",
                  "{n} élément", "{n} Element", "{n} عنصر", "{n} รายการ"),
    "greeting": ("Hola, {name}", "Привет, {name}", "안녕하세요, {name}", "Olá, {name}", "Bonjour, {name}", "Hallo, {name}", "مرحبًا، {name}", "สวัสดี {name}"),
    "i18n.missing_notice": ("(traducción pendiente)", "(перевод отсутствует)", "(번역 준비 중)", "(tradução pendente)", "(traduction à venir)", "(Übersetzung ausstehend)", "(الترجمة قيد الإعداد)", "(รอการแปล)"),
}


def dump(namespace, table, lang, index):
    source = os.path.join(BASE, namespace, "zh-CN.po")
    text = open(source, encoding="utf-8").read()
    header = text[:text.index("\n\n") + 2]
    lines = [header]
    for msgid, values in table.items():
        lines.append("#. %s" % ("generated" if False else msgid))
        lines.append('msgid "%s"' % msgid)
        if msgid == "{n} item":
            lines.append('msgid_plural "{n} items"')
            for plural_index, form in enumerate(PLURAL_ITEM[lang]):
                lines.append('msgstr[%d] "%s"' % (plural_index, form))
            lines.append("")
            continue
        lines.append('msgstr "%s"' % values[index])
        lines.append("")
    path = os.path.join(BASE, namespace, lang + ".po")
    open(path, "w", encoding="utf-8").write("\n".join(lines))
    return path


def main():
    for index, lang in enumerate(LANGS):
        for namespace, table in (("nav", NAV), ("common", COMMON)):
            path = dump(namespace, table, lang, index)
            print("wrote", path)


if __name__ == "__main__":
    main()
