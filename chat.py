import os
from langchain_community.vectorstores import Chroma
from langchain_community.embeddings import HuggingFaceEmbeddings
from langchain_openai import ChatOpenAI
from langchain_core.prompts import PromptTemplate
from langchain_core.output_parsers import StrOutputParser

# ================= 你的配置 =================
# ⚠️ 请通过环境变量设置，不要把密钥写死在代码里。
#   export ARK_API_KEY="你的key"
#   export MODEL_EP_ID="你的endpoint"
ARK_API_KEY = os.environ.get("ARK_API_KEY", "").strip()
MODEL_EP_ID = os.environ.get("MODEL_EP_ID", "").strip()
BASE_URL = os.environ.get("ARK_BASE_URL", "https://ark.cn-beijing.volces.com/api/v3")
if not ARK_API_KEY or not MODEL_EP_ID:
    raise SystemExit("请先设置环境变量 ARK_API_KEY 和 MODEL_EP_ID")
# ============================================

# 加载本地知识库
embedding = HuggingFaceEmbeddings(model_name="BAAI/bge-small-zh-v1.5")
db = Chroma(persist_directory="./chroma_db", embedding_function=embedding)

# 初始化大模型
llm = ChatOpenAI(
    api_key=ARK_API_KEY,
    base_url=BASE_URL,
    model=MODEL_EP_ID,
    temperature=0.1
)

# ====================== 核心：AI自动判断 ======================
def should_use_kb(query):
    prompt = PromptTemplate(
        template="""
请判断：回答用户问题，是否必须使用【内部私有知识库】？

以下情况【必须调用知识库】：
1. 问题涉及私人文档、内部资料、本地文件内容
2. 问题是具体业务、专属信息
3. 公开知识无法回答
4. AI本身不知道答案

以下情况【不需要调用知识库】：
1. 通用常识、公开知识
2. 简单聊天、问候
3. AI本身就知道答案

规则：
- 必须调用 → 输出 yes
- 不必调用 → 输出 no
- 只输出一个单词，不要其他内容

问题：{query}
""",
        input_variables=["query"]
    )
    chain = prompt | llm | StrOutputParser()
    res = chain.invoke({"query": query}).strip().lower()
    return res == "yes"

# 搜索知识库
def search_kb(query):
    docs = db.similarity_search(query, k=3)
    return "\n---\n".join([d.page_content for d in docs])

# 全自动回答
def answer(query):
    use_kb = should_use_kb(query)
    print(f"\n🤖 是否调用知识库：{use_kb}")

    if use_kb:
        context = search_kb(query)
        print("查到的资料内容:", context)
        if context:
            prompt = f"根据资料回答：\n{context}\n\n问题：{query}"
        else:
            prompt = query
    else:
        prompt = query

    return llm.invoke(prompt).content

# ====================== 运行 ======================
if __name__ == "__main__":
    print("✅ 本地知识库已启动（自动调用）")
    while True:
        q = input("\n提问：")
        if q == "exit":
            break
        res = answer(q)
        print("\n💡 回答：", res)