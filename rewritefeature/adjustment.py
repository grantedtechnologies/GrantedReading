from nltk.corpus import wordnet

synonyms = set()
for syn in wordnet.synset('dog.n.01'):
    for name in syn.lemma_names():
        synonyms.add(name)
print(synonyms)